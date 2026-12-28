"""客户端钩子协议数据（C4，反映当前行为）。

被 `scripts/build.py` 逐字拼接进 TopicDock 独立钩子产物并可经
`adapters.protocol_loader` 独立加载。双用途约束：Python ≥ 3.9 仅标准库、
零仓库内 import、无 PEP 604 `X | Y`、无 `from __future__ import annotations`、
不使用 `dataclass` / 类语法 NamedTuple。

每个客户端的 `all_edit_tools(client)` 并集是 `edit_tools` 与本协议保留的
`legacy_edit_tools` 之并：Cursor 为 7 名集合 `{Write, StrReplace, EditNotebook,
Edit, MultiEdit, NotebookEdit, ApplyPatch}`，其余客户端保持 5 名集合
`{Write, Edit, MultiEdit, NotebookEdit, ApplyPatch}`。Cursor 的
`session_env_fallbacks` 在 stdin 缺省 `conversation_id` 时依次回落
`$CURSOR_CONVERSATION_ID` → `$TOPICDOCK_SESSION_ID`。`env_file_var` 保留
generic / opencode 的 `TRAE_ENV_FILE` 回落分支（直调 CLI 行为保持）。
"""

from collections import namedtuple

ClientHookProtocol = namedtuple(
    "ClientHookProtocol",
    "name edit_tools extra_post_tool_matchers legacy_edit_tools "
    "session_stdin_keys session_env_fallbacks env_delivery_mode env_file_var",
    defaults=((), (), (), ("TOPICDOCK_SESSION_ID",), "none", None),
)

CLIENT_HOOK_PROTOCOLS = (
    ClientHookProtocol(
        "cursor",
        edit_tools=("Write", "StrReplace", "EditNotebook"),
        extra_post_tool_matchers=("Shell",),
        legacy_edit_tools=("Edit", "MultiEdit", "NotebookEdit", "ApplyPatch"),
        session_stdin_keys=("conversation_id", "session_id", "sessionId"),
        session_env_fallbacks=("CURSOR_CONVERSATION_ID", "TOPICDOCK_SESSION_ID"),
        env_delivery_mode="json_stdout",
    ),
    ClientHookProtocol(
        "claude",
        edit_tools=("Edit", "Write", "MultiEdit", "NotebookEdit"),
        extra_post_tool_matchers=("Bash",),
        legacy_edit_tools=("ApplyPatch",),
        session_stdin_keys=("session_id", "sessionId"),
        env_delivery_mode="file",
        env_file_var="CLAUDE_ENV_FILE",
    ),
    ClientHookProtocol(
        "trae",
        edit_tools=("Write", "Edit"),
        extra_post_tool_matchers=("RunCommand",),
        legacy_edit_tools=("MultiEdit", "NotebookEdit", "ApplyPatch"),
        session_stdin_keys=("session_id", "sessionId"),
        env_delivery_mode="file",
        env_file_var="TRAE_ENV_FILE",
    ),
    ClientHookProtocol(
        "trae-cn",
        edit_tools=("Write", "Edit"),
        extra_post_tool_matchers=("RunCommand",),
        legacy_edit_tools=("MultiEdit", "NotebookEdit", "ApplyPatch"),
        session_stdin_keys=("session_id", "sessionId"),
        env_delivery_mode="file",
        env_file_var="TRAE_ENV_FILE",
    ),
    ClientHookProtocol(
        "opencode",
        edit_tools=("Write", "Edit", "MultiEdit", "NotebookEdit"),
        legacy_edit_tools=("ApplyPatch",),
        session_stdin_keys=("session_id", "sessionId"),
        env_delivery_mode="none",
        env_file_var="TRAE_ENV_FILE",
    ),
    ClientHookProtocol(
        "generic",
        edit_tools=("Write", "Edit", "MultiEdit", "NotebookEdit"),
        legacy_edit_tools=("ApplyPatch",),
        session_stdin_keys=("session_id", "sessionId"),
        env_delivery_mode="file",
        env_file_var="TRAE_ENV_FILE",
    ),
)

CLIENT_HOOK_PROTOCOLS_BY_NAME = {
    entry.name: entry for entry in CLIENT_HOOK_PROTOCOLS
}

_DEFAULT_CLIENT_PROTOCOL = CLIENT_HOOK_PROTOCOLS_BY_NAME["generic"]


def get_client_protocol(client):
    """按 client 名（忽略大小写/空白）取协议条目；未知客户端回落 generic。"""
    key = str(client or "").strip().lower()
    return CLIENT_HOOK_PROTOCOLS_BY_NAME.get(key, _DEFAULT_CLIENT_PROTOCOL)


def all_edit_tools(client):
    """客户端编辑工具记账集合：edit_tools 与 legacy_edit_tools 的并集。"""
    entry = get_client_protocol(client)
    return frozenset(entry.edit_tools) | frozenset(entry.legacy_edit_tools)


def post_tool_matcher(client):
    """客户端 PostToolUse matcher 正则交替：edit_tools + 额外命令/工具名。"""
    entry = get_client_protocol(client)
    return "|".join((*entry.edit_tools, *entry.extra_post_tool_matchers))
