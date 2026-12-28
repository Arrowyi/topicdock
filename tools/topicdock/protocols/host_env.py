"""宿主会话环境变量协议（C3 子集，双用途切片）。

被 `scripts/build.py` 逐字拼接进 TopicDock 引擎产物（紧接
`watermark_recorder.py` 之前）并可经 `adapters.protocol_loader` 独立加载。
双用途约束：Python ≥ 3.9 仅标准库、零仓库内 import、无 PEP 604 `X | Y`、
无 `from __future__ import annotations`、不使用 `dataclass` / 类语法 NamedTuple
（消费产物顶部带有 future annotations，惰性加载的 dataclass 会因注解字符串失效）。

`HOST_ENV_BINDINGS` 是会话身份环境变量绑定的单一事实源：每条绑定给出承载
session id 的环境变量（`session_env`）、固定 client 名（`client`）或承载动态
client 名的环境变量（`client_env` + 缺省 `default_client`），以及必须同时
非空的附加环境变量（`required_env`）。
"""

import os
import re
from collections import namedtuple

SessionIdentity = namedtuple("SessionIdentity", "client session_id")

HostEnvBinding = namedtuple(
    "HostEnvBinding",
    "session_env client client_env default_client required_env",
    defaults=(None, None, "generic", ()),
)

# OpenCode / Cursor 静态绑定 + TopicDock 动态 client 绑定（按此顺序解析）。
HOST_ENV_BINDINGS = (
    HostEnvBinding("OPENCODE_SESSION_ID", "opencode"),
    HostEnvBinding("CURSOR_CONVERSATION_ID", "cursor"),
    HostEnvBinding(
        "TOPICDOCK_SESSION_ID",
        None,
        "TOPICDOCK_CLIENT",
        "generic",
    ),
)

# 静态最终清单：会话环境变量清洗键（安装器与测试共用）。
SESSION_ENV_SCRUB_KEYS = (
    "OPENCODE_SESSION_ID",
    "CURSOR_AGENT",
    "CURSOR_CONVERSATION_ID",
    "TOPICDOCK_SESSION_ID",
    "TOPICDOCK_CLIENT",
)

_SLUG_NOISE_RE = re.compile(r"[^a-z0-9-]+")


def normalize_client_slug(client):
    """client 归一为 `[a-z0-9-]` slug（与水位文件名同口径）。"""
    slug = _SLUG_NOISE_RE.sub("-", str(client or "generic").strip().lower())
    return slug.strip("-") or "generic"


def resolve_session_identities(env=None):
    """解析当前会话身份列表（按绑定表顺序，按 (归一化 client, session_id) 去重）。

    绑定规则：仅 OPENCODE_SESSION_ID → opencode；仅 CURSOR_CONVERSATION_ID →
    cursor（不要求 CURSOR_AGENT）；仅 TOPICDOCK_SESSION_ID → TOPICDOCK_CLIENT
    （或 generic）；多条同时非空各录一条（OPENCODE 在前、CURSOR 其次）。
    同一 (归一化 client slug, session_id) 去重只保留先见者（例如
    CURSOR_CONVERSATION_ID 与 TOPICDOCK_CLIENT=cursor 的同 id 合并为一条）。
    `env=None` 读取 `os.environ`。
    """
    mapping = os.environ if env is None else env
    identities = []
    seen = set()
    for binding in HOST_ENV_BINDINGS:
        session_id = str(mapping.get(binding.session_env) or "")
        if not session_id:
            continue
        if any(not str(mapping.get(name) or "") for name in binding.required_env):
            continue
        if binding.client is not None:
            client = binding.client
        elif binding.client_env:
            client = str(mapping.get(binding.client_env) or binding.default_client)
        else:
            client = binding.default_client
        key = (normalize_client_slug(client), session_id)
        if key in seen:
            continue
        seen.add(key)
        identities.append(SessionIdentity(client, session_id))
    return identities
