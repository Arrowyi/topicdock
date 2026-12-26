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
_CURSOR_EDIT_TOOLS = {
    "Write", "Edit", "MultiEdit", "NotebookEdit", "ApplyPatch",
}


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


# ---------- 环境文件写入 ----------


def _posix_quote(value: str) -> str:
    return '"' + (
        str(value).replace("\\", "\\\\").replace('"', '\\"')
        .replace("$", "\\$").replace("`", "\\`")
    ) + '"'


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def env_file_text(session_id: str, client: str, shell: str) -> str:
    if shell == "powershell":
        return (
            f"$env:TOPICDOCK_SESSION_ID = {_ps_quote(session_id)}\n"
            f"$env:TOPICDOCK_CLIENT = {_ps_quote(client)}\n"
        )
    return (
        f"export TOPICDOCK_SESSION_ID={_posix_quote(session_id)}\n"
        f"export TOPICDOCK_CLIENT={_posix_quote(client)}\n"
    )


def build_launcher(python_bin: str, hook_script: str, extra_args=(),
                   *, shell: str = "posix", managed_by: str = "topicdock") -> str:
    """安装用启动命令行：argv-only 引号 + 尾部 `; exit 0`（缺脚本/解释器也不阻塞）。"""
    tail = [str(arg) for arg in extra_args] + ["--managed-by", str(managed_by)]
    if shell == "powershell":
        parts = [_ps_quote(item) for item in [python_bin, hook_script, *tail]]
        return "& " + " ".join(parts) + " ; exit 0"
    parts = [shlex.quote(item) for item in [python_bin, hook_script, *tail]]
    return " ".join(parts) + " ; exit 0"


# ---------- stop-guard: 状态、锁、原子写 ----------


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


# ---------- stop-guard: 标量、开关与宿主判别 ----------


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


def _kill_switch_active() -> bool:
    value = str(os.environ.get("TOPICDOCK_STOP_GUARD") or "").strip().lower()
    return value in ("0", "false", "off", "no")


def _env_set(name: str) -> bool:
    return bool(os.environ.get(name))


def _stdin_has_cursor_marker(data: dict) -> bool:
    for key in ("cursor_version", "conversation_id", "hookEventName"):
        if key in data:
            return True
    return False


def _claude_native_stdin(data: dict, events) -> bool:
    event = data.get("hook_event_name")
    transcript = data.get("transcript_path")
    return (
        isinstance(event, str)
        and event in events
        and isinstance(transcript, str)
        and bool(transcript.strip())
    )


def _claude_leak_env() -> bool:
    for name in (
        "CURSOR_VERSION", "CURSOR_PROJECT_DIR", "GROK_HOOK_EVENT",
        "GROK_SESSION_ID", "TRAE_PROJECT_DIR", "TRAE_ENV_FILE",
    ):
        if _env_set(name):
            return True
    return False


def _host_discriminator(command: str, client_key: str, data: dict) -> bool:
    """stdin-first 宿主判别：被判别为其他宿主的导入载荷时响亮静默（0 字节）。"""
    if client_key == "claude":
        if command == "session-start":
            if _env_set("GROK_HOOK_EVENT"):
                return False
            if not _env_set("CLAUDE_ENV_FILE"):
                return False
            if _stdin_has_cursor_marker(data):
                return False
            # 注：CLAUDE_ENV_FILE 存在时按 --client 严格路由到 CLAUDE_ENV_FILE
            # （即使环境里同时泄漏 TRAE_ENV_FILE）。
            return True
        if command in ("prompt-submit", "post-tool-use", "stop-check"):
            if _stdin_has_cursor_marker(data):
                return False
            if _claude_native_stdin(
                data, ("UserPromptSubmit", "PostToolUse", "Stop")
            ):
                return True
            if _claude_leak_env():
                return False
            return True
        # probe / before-prompt / after-response: 泄漏载荷同样拒绝
        if _stdin_has_cursor_marker(data):
            return False
        if _claude_leak_env():
            return False
        return True
    if client_key == "cursor":
        if "hookEventName" in data:
            return False
        if (
            _env_set("GROK_HOOK_EVENT") or _env_set("GROK_SESSION_ID")
        ) and "cursor_version" not in data:
            return False
        return True
    return True


def _is_subagent_payload(data: dict) -> bool:
    for key in ("is_subagent", "isSubagent", "subagent"):
        if _as_bool(data.get(key)):
            return True
    for key in ("agent_id", "agentId", "agent_type", "agentType"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return True
        if value not in (None, "", False):
            return True
    for key in (
        "parentID", "parentId", "parent_id", "parent_session_id",
        "parentSessionId", "parent",
    ):
        value = data.get(key)
        if value not in (None, "", False):
            return True
    return False


# ---------- stop-guard: 文本/计时/水位解析 ----------


def _response_text(data: dict, guard: dict, client_key: str) -> str:
    for key in ("last_assistant_message", "response", "text", "message"):
        value = data.get(key)
        if isinstance(value, str) and value:
            return value
    if client_key == "cursor":
        return str(guard.get("cursor_last_response") or "")
    return ""


def _has_completion_signal(text: str) -> bool:
    return bool(text) and _COMPLETION_SIGNAL_RE.search(text) is not None


def _watermark_topics(watermark) -> dict:
    if not isinstance(watermark, dict):
        return {}
    topics = watermark.get("topics")
    return topics if isinstance(topics, dict) else {}


def _effective_save_at(watermark, guard: dict) -> float:
    values = [0.0]
    for entry in _watermark_topics(watermark).values():
        if isinstance(entry, dict):
            values.append(_to_float(entry.get("last_save_at"), 0.0))
    values.append(_to_float(guard.get("cursor_last_save_at"), 0.0))
    return max(values)


def _active_watermark_entry(watermark):
    for topic_id, entry in _watermark_topics(watermark).items():
        if isinstance(entry, dict) and entry.get("active"):
            return str(topic_id), entry
    return None, None


def _topic_sig(topic_id, head_hop, base_sha) -> str:
    return f"{topic_id}@{head_hop}@{str(base_sha or '')[:12]}"


def _current_topic_sig(watermark, guard: dict) -> str:
    topic_id, entry = _active_watermark_entry(watermark)
    if topic_id is not None:
        return _topic_sig(
            topic_id, entry.get("head_hop") or "", entry.get("base_sha") or ""
        )
    mounted = str(guard.get("cursor_mounted_topic") or "")
    head = str(guard.get("cursor_head_hop") or "")
    sha = str(guard.get("cursor_base_sha") or "")
    if mounted or head or sha:
        return _topic_sig(mounted, head, sha)
    return ""


def _cursor_tuple_nonempty(guard: dict) -> bool:
    return bool(
        str(guard.get("cursor_mounted_topic") or "")
        or str(guard.get("cursor_head_hop") or "")
        or str(guard.get("cursor_base_sha") or "")
    )


# ---------- stop-guard: Cursor Shell 输出解析 ----------


def _tool_name(data: dict) -> str:
    for key in ("tool_name", "toolName", "tool"):
        value = data.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _tool_input(data: dict) -> dict:
    for key in ("tool_input", "toolInput", "input"):
        value = data.get(key)
        if isinstance(value, dict):
            return value
    return {}


def _tool_output_info(data: dict):
    raw = data.get("tool_output")
    if raw is None:
        raw = data.get("toolOutput")
    if raw is None:
        raw = data.get("output")
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            raw = parsed
    exit_code = None
    text = ""
    if isinstance(raw, dict):
        for key in ("exitCode", "exit_code"):
            if key in raw:
                exit_code = raw[key]
                break
        for key in ("stdout", "output", "result", "text"):
            value = raw.get(key)
            if isinstance(value, str):
                text = value
                break
    if exit_code is None:
        for key in ("exitCode", "exit_code"):
            if key in data:
                exit_code = data[key]
                break
    if not text:
        for key in ("stdout", "output"):
            value = data.get(key)
            if isinstance(value, str):
                text = value
                break
    ok_exit = False
    if exit_code is not None and not isinstance(exit_code, bool):
        try:
            ok_exit = int(exit_code) == 0
        except (TypeError, ValueError):
            ok_exit = False
    return ok_exit, text


def _split_command_lines(command: str) -> list:
    """按未加引号的换行切分命令；引号内的换行留在同一片段中。"""
    pieces = []
    current = []
    quote = ""
    escaped = False
    length = len(command)
    index = 0
    while index < length:
        char = command[index]
        index += 1
        if escaped:
            current.append(char)
            escaped = False
            continue
        if char == "\\" and quote != "'":
            current.append(char)
            escaped = True
            continue
        if quote:
            current.append(char)
            if char == quote:
                quote = ""
            continue
        if char in ("'", '"'):
            quote = char
            current.append(char)
            continue
        if char == "\r" and index < length and command[index] == "\n":
            continue
        if char == "\n":
            pieces.append("".join(current))
            current = []
            continue
        current.append(char)
    pieces.append("".join(current))
    return pieces


def _split_command_segments(command: str) -> list:
    tokens = []
    try:
        for chunk in _split_command_lines(command):
            if not chunk.strip():
                continue
            lexer = shlex.shlex(chunk, posix=True, punctuation_chars=";&|")
            lexer.whitespace_split = True
            chunk_tokens = list(lexer)
            if tokens and chunk_tokens:
                tokens.append(";")
            tokens.extend(chunk_tokens)
    except ValueError:
        tokens = command.split()
    if any(token in ("-h", "--help") for token in tokens):
        return None
    segments = []
    current = []
    for token in tokens:
        if token and all(char in ";&|" for char in token):
            if current:
                segments.append(current)
                current = []
        else:
            current.append(token)
    if current:
        segments.append(current)
    return segments


def _first_subcommand(tokens: list) -> str:
    value_options = {
        "--store-dir", "--session-id", "--client", "--actor", "--summary",
        "--json-file", "--path", "--hop", "--trace", "--topic", "--scope",
    }
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.startswith("-"):
            if "=" in token:
                index += 1
                continue
            if token in value_options:
                index += 2
                continue
            index += 1
            continue
        return token
    return ""


def _parse_topicdock_invocation(command: str):
    """命令是否调用 topicdock / td / topicdock.py；返回子命令名或 None。"""
    if not isinstance(command, str) or not command.strip():
        return None
    segments = _split_command_segments(command)
    if segments is None:
        return None
    for segment in segments:
        index = 0
        while index < len(segment) and re.match(
            r"^[A-Za-z_][A-Za-z0-9_]*=", segment[index]
        ):
            index += 1
        if index >= len(segment):
            continue
        exe = os.path.basename(segment[index])
        start = None
        if exe in ("topicdock", "td", "topicdock.py"):
            start = index + 1
        elif exe.startswith("python"):
            for pos in range(index + 1, len(segment)):
                if os.path.basename(segment[pos]) == "topicdock.py":
                    start = pos + 1
                    break
        if start is not None:
            return _first_subcommand(segment[start:])
    return None


def _parse_topicdock_output(text: str):
    if not isinstance(text, str):
        return None
    clean = _strip_control(text).strip()
    if not clean:
        return None
    candidate = clean
    try:
        obj = json.loads(candidate)
    except ValueError:
        obj = None
    if obj is None and "{" in clean and "}" in clean:
        start = clean.find("{")
        end = clean.rfind("}")
        if end > start:
            try:
                obj = json.loads(clean[start:end + 1])
            except ValueError:
                obj = None
    if isinstance(obj, dict) and obj.get("status") == "OK":
        topic_id = str(obj.get("topic_id") or "")
        head_hop = str(obj.get("head_hop") or "")
        base_sha = str(obj.get("base_sha") or "")
        if (
            _ID_TOPIC_RE.fullmatch(topic_id) is not None
            and _ID_HOP_RE.fullmatch(head_hop) is not None
            and _HEX_RE.fullmatch(base_sha) is not None
        ):
            return topic_id, head_hop, base_sha
    match = _ANCHOR_RE.search(clean)
    if match is not None:
        topic_id, head_hop, base_sha = match.group(1), match.group(2), match.group(3)
        if (
            _ID_TOPIC_RE.fullmatch(topic_id) is not None
            and _ID_HOP_RE.fullmatch(head_hop) is not None
            and _HEX_RE.fullmatch(base_sha) is not None
        ):
            return topic_id, head_hop, base_sha
    fields = {}
    for line in clean.splitlines():
        matched = re.match(
            r"^\s*(status|topic_id|head_hop|base_sha)\s*:\s*(.+?)\s*$", line
        )
        if matched is not None:
            fields[matched.group(1)] = matched.group(2)
    if str(fields.get("status", "")).strip() == "OK":
        topic_id = str(fields.get("topic_id", "")).strip()
        head_hop = str(fields.get("head_hop", "")).strip()
        base_sha = str(fields.get("base_sha", "")).strip()
        if (
            _ID_TOPIC_RE.fullmatch(topic_id) is not None
            and _ID_HOP_RE.fullmatch(head_hop) is not None
            and (base_sha == "" or _HEX_RE.fullmatch(base_sha) is not None)
        ):
            return topic_id, head_hop, base_sha
    return None


# ---------- 子命令 helpers ----------


def _write_json_line(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")


def _read_stdin_json(args) -> dict:
    if not getattr(args, "stdin", False):
        return {}
    try:
        data = json.loads(sys.stdin.read() or "{}")
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _resolve_session_client(args, data: dict) -> tuple:
    client = str(
        getattr(args, "client", None)
        or data.get("client")
        or os.environ.get("TOPICDOCK_CLIENT")
        or "generic"
    )
    client_key = client.strip().lower()
    if client_key == "cursor":
        session = (
            getattr(args, "session_id", None)
            or data.get("conversation_id")
            or data.get("session_id")
            or data.get("sessionId")
            or os.environ.get("TOPICDOCK_SESSION_ID")
            or ""
        )
    else:
        session = (
            getattr(args, "session_id", None)
            or data.get("session_id")
            or data.get("sessionId")
            or os.environ.get("TOPICDOCK_SESSION_ID")
            or ""
        )
    return str(session), client


def _append_env_file(target, session: str, client: str, shell: str) -> None:
    try:
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        needs_newline = False
        if target.is_file():
            try:
                existing = target.read_text(encoding="utf-8")
                needs_newline = bool(existing) and not existing.endswith("\n")
            except (OSError, UnicodeDecodeError):
                needs_newline = False
        # 共享环境文件：追加写入，保留其他钩子已写入的 export。
        with target.open("a", encoding="utf-8") as handle:
            if needs_newline:
                handle.write("\n")
            handle.write(env_file_text(session, client, shell))
    except (OSError, ValueError):
        pass


def _rescue_prompt(kind: str, topic_sig: str) -> str:
    topic_id = str(topic_sig or "").split("@")[0]
    if kind == "extreme":
        body = (
            "This autonomous session produced substantial unsaved work "
            "without a mounted topic. If a convergence node was reached, "
            "mount or save the appropriate topic now (topicdock use / "
            "topicdock match --recent, then topicdock save) and echo the "
            "⚓ TopicDock line."
        )
    elif kind == "quiet_wrapup":
        body = (
            f"Wrap-up checkpoint on mounted topic '{topic_id}': if a "
            "convergence node was reached, call topicdock save now before "
            "replying and echo the ⚓ TopicDock line."
        )
    else:
        body = (
            f"This turn produced substantive unsaved work on mounted topic "
            f"'{topic_id}'. If a convergence node was reached, call "
            "topicdock save now before replying and echo the ⚓ TopicDock line."
        )
    return (
        _STOP_GUARD_SENTINEL + " " + body + " "
        "If no convergence node was reached, reply with a 1-line no-op "
        "and do not call topicdock save."
    )


def _passive_nudge_text() -> str:
    return (
        _STOP_GUARD_SENTINEL + " No topic is mounted in this session yet. "
        "If a durable convergence node or resumable topic exists, run "
        "topicdock match --recent / topicdock use and save with topicdock "
        "save; otherwise ignore this one-line reminder."
    )


def _emit_stop_rescue(client_key: str, prompt_text: str) -> None:
    if client_key in ("claude", "trae", "trae-cn"):
        _write_json_line({"decision": "block", "reason": prompt_text})
    elif client_key == "cursor":
        message = prompt_text
        if not message.startswith(_STOP_GUARD_SENTINEL):
            message = _STOP_GUARD_SENTINEL + " " + message
        _write_json_line({"followup_message": message})
    elif client_key == "opencode":
        _write_json_line({
            "action": "resume",
            "reason": prompt_text,
            "description": "TopicDock stop-guard rescue",
        })
    else:
        _write_json_line({"decision": "block", "reason": prompt_text})


# ---------- 子命令 ----------


def _cmd_session_start(args) -> None:
    data = _read_stdin_json(args)
    session, client = _resolve_session_client(args, data)
    client_key = client.strip().lower()
    if not _host_discriminator("session-start", client_key, data):
        return
    explicit_env_file = getattr(args, "env_file", None)
    shell = str(
        getattr(args, "shell", None)
        or ("powershell" if os.name == "nt" else "posix")
    )
    json_env = None
    env_file = ""
    if client_key == "cursor":
        if session:
            json_env = {
                "env": {
                    "TOPICDOCK_SESSION_ID": session,
                    "TOPICDOCK_CLIENT": "cursor",
                }
            }
    elif client_key == "claude":
        env_file = str(
            explicit_env_file or os.environ.get("CLAUDE_ENV_FILE") or ""
        )
    elif client_key in ("trae", "trae-cn"):
        env_file = str(
            explicit_env_file or os.environ.get("TRAE_ENV_FILE") or ""
        )
    else:
        env_file = str(
            explicit_env_file or os.environ.get("TRAE_ENV_FILE") or ""
        )
    if json_env is None and session and env_file:
        _append_env_file(env_file, session, client, shell)
    if session:
        guard_path = _guard_file_path(client, session)
        with _GuardLockContext(guard_path) as locked:
            if locked:
                guard = _load_guard(guard_path)
                guard["session_started"] = True
                _try_save_guard(guard_path, guard)
    try:
        _gc_watermarks()
    except BaseException:
        pass
    try:
        _gc_stop_guard()
    except BaseException:
        pass
    if json_env is not None:
        _write_json_line(json_env)


def _cmd_prompt_submit(args) -> None:
    data = _read_stdin_json(args)
    session, client = _resolve_session_client(args, data)
    client_key = client.strip().lower()
    if not _host_discriminator("prompt-submit", client_key, data):
        return
    if not session:
        return
    nudge = ""
    guard_path = _guard_file_path(client, session)
    with _GuardLockContext(guard_path) as locked:
        if locked:
            guard = _load_guard(guard_path)
            guard["turn_started_at"] = time.time()
            guard["turn_seq"] = _to_int(guard.get("turn_seq"), 0) + 1
            guard["turn_files_changed"] = 0
            guard["turn_tool_calls"] = 0
            guard["is_stop_followup"] = False
            nudge = str(guard.get("pending_nudge") or "")
            guard["pending_nudge"] = ""
            if not _try_save_guard(guard_path, guard):
                nudge = ""
    watermark = _load_watermark(client, session)
    pointer = ""
    if watermark is not None:
        pointer = render_pointer(probe_watermark(watermark))
    combined = "\n".join(part for part in (nudge, pointer) if part)
    if not combined:
        return
    payload = {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": combined,
        }
    }
    _write_json_line(payload)


def _cmd_probe(args) -> None:
    data = _read_stdin_json(args)
    session, client = _resolve_session_client(args, data)
    client_key = client.strip().lower()
    if not _host_discriminator("probe", client_key, data):
        return
    if not session:
        return
    stamp_turn = bool(getattr(args, "stamp_turn", False))
    nudge = ""
    turn_started_at = 0.0
    if stamp_turn:
        if not _kill_switch_active():
            guard_path = _guard_file_path(client, session)
            with _GuardLockContext(guard_path) as locked:
                if locked:
                    guard = _load_guard(guard_path)
                    now = time.time()
                    guard["turn_started_at"] = now
                    guard["turn_seq"] = _to_int(guard.get("turn_seq"), 0) + 1
                    guard["turn_files_changed"] = 0
                    guard["turn_tool_calls"] = 0
                    guard["is_stop_followup"] = False
                    nudge = str(guard.get("pending_nudge") or "")
                    guard["pending_nudge"] = ""
                    if not _try_save_guard(guard_path, guard):
                        nudge = ""
                    turn_started_at = now
    else:
        guard = _load_guard(_guard_file_path(client, session))
        parsed = _to_float_or_none(guard.get("turn_started_at"))
        turn_started_at = parsed if parsed is not None else 0.0
    output_format = str(getattr(args, "format", None) or "")
    if not output_format:
        output_format = "json" if getattr(args, "json", False) else "pointer"
    watermark = _load_watermark(client, session)
    if watermark is None:
        if stamp_turn and output_format == "json":
            result = {
                "v": 1,
                "status": "UNAVAILABLE_SKIP",
                "changed": False,
                "items": [],
                "pointer": "",
                "nudge": nudge,
                "turn_started_at": float(turn_started_at),
            }
            _write_json_line(result)
        return
    result = probe_watermark(watermark)
    pointer = render_pointer(result)
    if output_format == "json":
        output = dict(result)
        output["pointer"] = pointer
        output["nudge"] = nudge
        output["turn_started_at"] = float(turn_started_at)
        _write_json_line(output)
        return
    if pointer:
        sys.stdout.write(pointer + "\n")


def _cmd_before_prompt(args) -> None:
    data = _read_stdin_json(args)
    session, client = _resolve_session_client(args, data)
    client_key = client.strip().lower()
    if _kill_switch_active():
        return
    if not _host_discriminator("before-prompt", client_key, data):
        return
    if session:
        prompt = data.get("prompt")
        prompt_text = prompt if isinstance(prompt, str) else ""
        guard_path = _guard_file_path(client, session)
        with _GuardLockContext(guard_path) as locked:
            if locked:
                guard = _load_guard(guard_path)
                if prompt_text.startswith(_STOP_GUARD_SENTINEL):
                    guard["is_stop_followup"] = True
                else:
                    guard["turn_started_at"] = time.time()
                    guard["turn_seq"] = _to_int(guard.get("turn_seq"), 0) + 1
                    guard["turn_files_changed"] = 0
                    guard["turn_tool_calls"] = 0
                    guard["is_stop_followup"] = False
                _try_save_guard(guard_path, guard)
    _write_json_line({"continue": True})


def _cmd_post_tool_use(args) -> None:
    data = _read_stdin_json(args)
    session, client = _resolve_session_client(args, data)
    client_key = client.strip().lower()
    if _kill_switch_active():
        return
    if not _host_discriminator("post-tool-use", client_key, data):
        return
    if not session:
        return
    guard_path = _guard_file_path(client, session)
    emit_nudge = ""
    with _GuardLockContext(guard_path) as locked:
        if not locked:
            return
        guard = _load_guard(guard_path)
        guard["turn_tool_calls"] = _to_int(guard.get("turn_tool_calls"), 0) + 1
        tool = _tool_name(data)
        if tool in _CURSOR_EDIT_TOOLS:
            guard["turn_files_changed"] = (
                _to_int(guard.get("turn_files_changed"), 0) + 1
            )
            guard["cumulative_files_changed"] = (
                _to_int(guard.get("cumulative_files_changed"), 0) + 1
            )
        if client_key == "cursor" and tool.strip().lower() == "shell":
            tool_input = _tool_input(data)
            command = tool_input.get("command") if isinstance(tool_input, dict) else ""
            if not command:
                command = data.get("command")
            subcommand = _parse_topicdock_invocation(str(command or ""))
            if subcommand is not None:
                ok_exit, output_text = _tool_output_info(data)
                if ok_exit:
                    parsed = _parse_topicdock_output(output_text)
                    if parsed is not None:
                        topic_id, head_hop, base_sha = parsed
                        guard["cursor_mounted_topic"] = topic_id
                        guard["cursor_head_hop"] = head_hop
                        guard["cursor_base_sha"] = base_sha
                        if subcommand in ("save", "merge"):
                            guard["cursor_last_save_at"] = time.time()
        if client_key == "cursor":
            pending = str(guard.get("pending_nudge") or "")
            if pending:
                guard["pending_nudge"] = ""
                emit_nudge = pending
        saved = _try_save_guard(guard_path, guard)
    if emit_nudge and saved:
        _write_json_line({"additional_context": emit_nudge})


def _cmd_after_response(args) -> None:
    data = _read_stdin_json(args)
    session, client = _resolve_session_client(args, data)
    client_key = client.strip().lower()
    if _kill_switch_active():
        return
    if not _host_discriminator("after-response", client_key, data):
        return
    if not session:
        return
    guard_path = _guard_file_path(client, session)
    with _GuardLockContext(guard_path) as locked:
        if not locked:
            return
        guard = _load_guard(guard_path)
        text = data.get("text")
        guard["cursor_last_response"] = (
            text if isinstance(text, str) else ""
        )[:4000]
        _try_save_guard(guard_path, guard)


def _cmd_stop_check(args) -> None:
    data = _read_stdin_json(args)
    session, client = _resolve_session_client(args, data)
    client_key = client.strip().lower()
    # ---- pre-checks (before Phase A) ----
    if _kill_switch_active():
        return
    if not _host_discriminator("stop-check", client_key, data):
        return
    if not session:
        return
    if _is_subagent_payload(data):
        return
    if client_key == "cursor" and data.get("status") != "completed":
        return
    background = data.get("background_tasks")
    if background:
        if isinstance(background, (list, dict, tuple, set)):
            if len(background) > 0:
                return
        else:
            return
    watermark = _load_watermark(client, session)
    guard_path = _guard_file_path(client, session)
    with _GuardLockContext(guard_path) as locked:
        if not locked:
            return
        guard = _load_guard(guard_path)
        before = dict(guard)
        effective_stop_followup = (
            _as_bool(data.get("stop_hook_active"))
            or (
                client_key in ("trae", "trae-cn")
                and _to_int(data.get("loop_count"), 0) > 0
            )
            or (
                client_key == "cursor"
                and _as_bool(guard.get("is_stop_followup"))
            )
        )
        text = _response_text(data, guard, client_key)

        # ---- PHASE A: accounting FIRST (runs before bypasses) ----
        effective_save_at = _effective_save_at(watermark, guard)
        current_sig = _current_topic_sig(watermark, guard)
        real_save_occurred = effective_save_at > _to_float(
            guard.get("last_observed_save_at"), 0.0
        )
        if real_save_occurred:
            guard["last_observed_save_at"] = effective_save_at
            guard["consecutive_declines"] = 0
            guard["substantive_turns_since_save"] = 0
            guard["substantive_turns_since_rescue"] = 0
            guard["quiet_topic_sig"] = ""
            guard["quiet_wrapup_used"] = False
            guard["pending_rescue_eval"] = False
        quiet_sig = str(guard.get("quiet_topic_sig") or "")
        if (
            quiet_sig
            and current_sig
            and quiet_sig.split("@")[0] != current_sig.split("@")[0]
        ):
            guard["quiet_topic_sig"] = ""
            guard["quiet_wrapup_used"] = False
            guard["consecutive_declines"] = 0
        if _as_bool(guard.get("pending_rescue_eval")):
            guard["pending_rescue_eval"] = False
            if not real_save_occurred:
                declines = _to_int(guard.get("consecutive_declines"), 0) + 1
                guard["consecutive_declines"] = declines
                guard["substantive_turns_since_rescue"] = 0
                if declines == 3:
                    guard["quiet_topic_sig"] = current_sig
                    guard["quiet_wrapup_used"] = False
        turn_seq = _to_int(guard.get("turn_seq"), 0)
        if (
            not effective_stop_followup
            and _to_int(guard.get("last_counted_turn_seq"), 0) != turn_seq
        ):
            guard["last_counted_turn_seq"] = turn_seq
            if client_key == "opencode":
                stdin_files = max(0, _to_int(data.get("turn_files_changed"), 0))
                stdin_tools = max(0, _to_int(data.get("turn_tool_calls"), 0))
                guard["cumulative_files_changed"] = (
                    _to_int(guard.get("cumulative_files_changed"), 0)
                    + stdin_files
                )
                guard["turn_files_changed"] = (
                    _to_int(guard.get("turn_files_changed"), 0) + stdin_files
                )
                guard["turn_tool_calls"] = (
                    _to_int(guard.get("turn_tool_calls"), 0) + stdin_tools
                )
            turn_files_changed = _to_int(guard.get("turn_files_changed"), 0)
            turn_tool_calls = _to_int(guard.get("turn_tool_calls"), 0)
            substantive = (
                turn_files_changed >= 1
                or turn_tool_calls >= 3
                or len(text) >= 600
            )
            if substantive:
                guard["substantive_turns_since_save"] = (
                    _to_int(guard.get("substantive_turns_since_save"), 0) + 1
                )
                guard["substantive_turns_since_rescue"] = (
                    _to_int(guard.get("substantive_turns_since_rescue"), 0) + 1
                )
                guard["total_substantive_turns"] = (
                    _to_int(guard.get("total_substantive_turns"), 0) + 1
                )
                if guard.get("is_stop_followup"):
                    guard["is_stop_followup"] = False
        if guard != before:
            _try_save_guard(guard_path, guard)
            before = dict(guard)

        # ---- PHASE B: hard bypasses, in order ----
        turn_started_guard = _to_float_or_none(guard.get("turn_started_at"))
        stdin_turn_start = _to_float_or_none(data.get("turn_started_at"))
        turn_start = (
            turn_started_guard
            if turn_started_guard is not None
            else stdin_turn_start
        )
        reminded_seq = guard.get("reminded_turn_seq")
        reminded_start = _to_float_or_none(guard.get("reminded_turn_started_at"))
        if effective_stop_followup:
            return
        if (
            (
                turn_started_guard is not None
                and reminded_start == turn_started_guard
            )
            or (turn_seq > 0 and reminded_seq == turn_seq)
        ):
            return
        if turn_started_guard is None and stdin_turn_start is None:
            if not (
                effective_save_at == 0.0
                and reminded_seq != turn_seq
            ):
                return
        if turn_start is not None and effective_save_at >= turn_start:
            return
        propagation_not_proven = (
            not _as_bool(guard.get("session_started"))
            and client_key != "opencode"
            and _to_float(guard.get("cursor_last_save_at"), 0.0) == 0.0
        )
        if propagation_not_proven and _ANCHOR_RE.search(text or ""):
            return
        turn_files_changed = _to_int(guard.get("turn_files_changed"), 0)
        turn_tool_calls = _to_int(guard.get("turn_tool_calls"), 0)
        if (
            turn_files_changed == 0
            and turn_tool_calls < 3
            and (
                len(text) < 300
                or text.rstrip().endswith(("?", "？"))
            )
        ):
            return

        # ---- PHASE C: decision & true adaptive backoff ----
        active_tid, _active_entry = _active_watermark_entry(watermark)
        mounted = (
            active_tid is not None or _cursor_tuple_nonempty(guard)
        )
        if mounted:
            declines = _to_int(guard.get("consecutive_declines"), 0)
            files = _to_int(guard.get("turn_files_changed"), 0)
            tools = _to_int(guard.get("turn_tool_calls"), 0)
            subs_save = _to_int(guard.get("substantive_turns_since_save"), 0)
            subs_rescue = _to_int(
                guard.get("substantive_turns_since_rescue"), 0
            )
            completion = _has_completion_signal(text)
            ordinary = (
                files >= 1
                or tools >= 3
                or subs_save >= 3
                or (len(text) >= 600 and completion)
            )
            fire = False
            quiet_hatch = False
            if declines <= 0:
                fire = ordinary
            elif declines == 1:
                fire = subs_rescue >= 6 and ordinary
            elif declines == 2:
                fire = subs_rescue >= 12 and ordinary
            else:
                if (
                    not _as_bool(guard.get("quiet_wrapup_used"))
                    and len(text) >= 800
                    and completion
                    and (subs_rescue >= 12 or files >= 3)
                ):
                    fire = True
                    quiet_hatch = True
            if fire:
                if quiet_hatch:
                    guard["quiet_wrapup_used"] = True
                guard["reminded_turn_started_at"] = turn_start
                guard["reminded_turn_seq"] = turn_seq
                guard["pending_rescue_eval"] = True
                if not _try_save_guard(guard_path, guard):
                    return
                prompt_text = _rescue_prompt(
                    "quiet_wrapup" if quiet_hatch else "mounted",
                    current_sig,
                )
                _emit_stop_rescue(client_key, prompt_text)
                return
            if guard != before:
                _try_save_guard(guard_path, guard)
            if client_key == "opencode":
                _write_json_line({
                    "action": "none", "reason": "", "description": "",
                })
            return

        # SCENARIO 2: unmounted + propagation proven
        cursor_turn_tools_seen = (
            client_key == "cursor"
            and (
                turn_seq > 0
                or _to_int(guard.get("turn_tool_calls"), 0) > 0
                or _to_int(guard.get("cumulative_files_changed"), 0) > 0
                or bool(str(guard.get("cursor_mounted_topic") or ""))
                or bool(str(guard.get("cursor_head_hop") or ""))
                or bool(str(guard.get("cursor_base_sha") or ""))
                or _to_float(guard.get("cursor_last_save_at"), 0.0) > 0.0
                or bool(str(guard.get("cursor_last_response") or ""))
            )
        )
        propagation_proven = (
            _as_bool(guard.get("session_started"))
            or client_key == "opencode"
            or cursor_turn_tools_seen
        )
        if not propagation_proven:
            if guard != before:
                _try_save_guard(guard_path, guard)
            return
        files = _to_int(guard.get("turn_files_changed"), 0)
        tools = _to_int(guard.get("turn_tool_calls"), 0)
        extreme = (
            not _as_bool(guard.get("extreme_rescued"))
            and (
                files >= 3
                or (tools >= 10 and len(text) >= 600)
            )
        )
        if extreme:
            guard["extreme_rescued"] = True
            guard["passive_nudged"] = True
            guard["reminded_turn_started_at"] = turn_start
            guard["reminded_turn_seq"] = turn_seq
            if not _try_save_guard(guard_path, guard):
                return
            _emit_stop_rescue(client_key, _rescue_prompt("extreme", ""))
            return
        if (
            not _as_bool(guard.get("passive_nudged"))
            and (
                _to_int(guard.get("total_substantive_turns"), 0) >= 4
                or _to_int(guard.get("cumulative_files_changed"), 0) >= 2
            )
        ):
            guard["passive_nudged"] = True
            guard["pending_nudge"] = _passive_nudge_text()
            _try_save_guard(guard_path, guard)
            if client_key == "opencode":
                _write_json_line({
                    "action": "none", "reason": "", "description": "",
                })
            return
        if guard != before:
            _try_save_guard(guard_path, guard)
        if client_key == "opencode":
            _write_json_line({
                "action": "none", "reason": "", "description": "",
            })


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


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="topicdock_hook", description="TopicDock lock-free sync hook / probe"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    start = subparsers.add_parser("session-start", help="write session env file")
    start.add_argument("--session-id", dest="session_id", default=None)
    start.add_argument("--client", default=None)
    start.add_argument("--env-file", dest="env_file", default=None)
    start.add_argument("--shell", choices=("posix", "powershell"), default=None)
    start.add_argument("--stdin", action="store_true")
    start.set_defaults(handler=_cmd_session_start)
    prompt = subparsers.add_parser("prompt-submit", help="UserPromptSubmit hook")
    prompt.add_argument("--session-id", dest="session_id", default=None)
    prompt.add_argument("--client", default=None)
    prompt.add_argument("--stdin", action="store_true")
    prompt.set_defaults(handler=_cmd_prompt_submit)
    probe = subparsers.add_parser("probe", help="lock-free read-only probe")
    probe.add_argument("--session-id", dest="session_id", default=None)
    probe.add_argument("--client", default=None)
    probe.add_argument("--stdin", action="store_true")
    probe.add_argument("--json", action="store_true")
    probe.add_argument("--format", choices=("json", "pointer"), default=None)
    probe.add_argument("--stamp-turn", dest="stamp_turn", action="store_true")
    probe.set_defaults(handler=_cmd_probe)
    for name, handler in (
        ("before-prompt", _cmd_before_prompt),
        ("post-tool-use", _cmd_post_tool_use),
        ("after-response", _cmd_after_response),
        ("stop-check", _cmd_stop_check),
    ):
        sub = subparsers.add_parser(name)
        sub.add_argument("--session-id", dest="session_id", default=None)
        sub.add_argument("--client", default=None)
        sub.add_argument("--stdin", action="store_true")
        sub.set_defaults(handler=handler)
    return parser


def _strip_managed_by(argv: list) -> list:
    out: list = []
    skip_next = False
    for item in argv:
        if skip_next:
            skip_next = False
            continue
        if item == "--managed-by":
            skip_next = True
            continue
        if item.startswith("--managed-by="):
            continue
        out.append(item)
    return out


def _run(argv: list) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(_strip_managed_by(list(argv)))
    except SystemExit:
        return 0
    handler = getattr(args, "handler", None)
    if handler is None:
        return 0
    handler(args)
    return 0


def main(argv=None) -> int:
    """永远 exit 0（BaseException 兜底）；`exit_on_error=False` 语义。"""
    try:
        arguments = list(sys.argv[1:] if argv is None else argv)
        return _run(arguments)
    except BaseException:
        return 0


if __name__ == "__main__":
    sys.exit(main())
