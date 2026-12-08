#!/usr/bin/env python3
"""TopicDock 独立同步钩子 / 锁自由探针（design M5/C1/C3）。

单文件、仅标准库、Python ≥ 3.9、快速启动。三个子命令：

- `session-start`：TRAE `SessionStart` —— 把 `TOPICDOCK_SESSION_ID` /
  `TOPICDOCK_CLIENT` 写入 `$TRAE_ENV_FILE`（POSIX `export K="V"` /
  PowerShell `$env:K = 'V'`），空 stdout；顺带做白名单水位 GC。
- `prompt-submit`：TRAE `UserPromptSubmit` —— 只读水位；未变化 **0 字节 stdout**；
  变化时输出 `hookSpecificOutput.additionalContext` JSON。
- `probe`：OpenCode V2 插件 / Cursor / 手工 CLI —— `--session-id` 或
  `--stdin --json`，`--format json|pointer`。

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
from pathlib import Path

_ID_TOPIC_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_ID_HOP_RE = re.compile(r"^H\d+$")
_ID_KUID_RE = re.compile(r"^[0-9a-f]{32}$")
_ID_ITEM_RE = re.compile(r"^[CRQA]\d+$")
_HEX_RE = re.compile(r"^[0-9a-f]+$")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# 契约别名（design C1/C3 的命名面）
_TOPIC_ID_RE = _ID_TOPIC_RE
_KNOWLEDGE_SLUG_RE = _ID_TOPIC_RE
_ITEM_ID_RE = _ID_ITEM_RE
_PENDING_GLOB = ".topicdock-*-pending.json"
_POINTER_LIMIT = 600


def resolve_state_dir() -> Path:
    """`${XDG_STATE_HOME:-~/.local/share}/topicdock`（engine 同口径）。"""
    base = os.environ.get("XDG_STATE_HOME") or ""
    root = Path(base).expanduser() if base else Path.home() / ".local" / "share"
    return root / "topicdock"


def resolve_watermark_dir() -> Path:
    """`${TOPICDOCK_WATERMARK_DIR:-<state_dir>/watermarks}`（engine 同口径）。"""
    override = os.environ.get("TOPICDOCK_WATERMARK_DIR") or ""
    return Path(override).expanduser() if override else resolve_state_dir() / "watermarks"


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


def _absorbed_target(conn, k_uid: str):
    seen = set()
    current = str(k_uid)
    for _ in range(16):
        row = conn.execute(
            "SELECT target_k_uid FROM knowledge_absorbed WHERE absorbed_uid=?",
            (current,),
        ).fetchone()
        if row is None:
            return None
        current = str(row[0])
        if current in seen:
            return current
        seen.add(current)
        alive = conn.execute(
            "SELECT 1 FROM knowledge_docs WHERE k_uid=?", (current,)
        ).fetchone()
        if alive is not None:
            return current
    return current


def _slug_of(conn, k_uid: str) -> str:
    row = conn.execute(
        "SELECT k_slug FROM knowledge_docs WHERE k_uid=?", (str(k_uid),)
    ).fetchone()
    return str(row[0]) if row is not None else ""


def _knowledge_redirect(conn, k_uid: str):
    """返回 (state, merged_into_uid, merged_into_slug) 或 None（存活）。"""
    row = conn.execute(
        "SELECT head_rev_oid, k_slug, md_sha256 FROM knowledge_docs WHERE k_uid=?",
        (str(k_uid),),
    ).fetchone()
    if row is not None:
        return None
    target = _absorbed_target(conn, k_uid)
    if target is not None:
        return ("MERGED", target, _slug_of(conn, target))
    tomb = conn.execute(
        "SELECT merged_into_uid FROM knowledge_tombstones WHERE uid=?",
        (str(k_uid),),
    ).fetchone()
    if tomb is not None:
        merged_into = str(tomb[0] or "")
        if merged_into:
            return ("MERGED", merged_into, _slug_of(conn, merged_into))
        return ("DELETED", "", "")
    return ("MISSING_OR_MERGED", "", "")


def _bound_entries(conn, topic_id: str, entry: dict) -> list:
    bound = entry.get("known_bound_k")
    if not isinstance(bound, dict):
        return []
    changes: list = []
    for k_uid, signature in bound.items():
        k_uid = _safe(k_uid, _ID_KUID_RE)
        if not k_uid:
            continue
        ref = conn.execute(
            "SELECT 1 FROM topic_knowledge_refs WHERE topic_id=? AND k_uid=?",
            (topic_id, k_uid),
        ).fetchone()
        if ref is None:
            changes.append({"k_uid": k_uid, "state": "UNBOUND"})
            continue
        row = conn.execute(
            "SELECT head_rev_oid, k_slug FROM knowledge_docs WHERE k_uid=?",
            (k_uid,),
        ).fetchone()
        if row is None:
            redirect = _knowledge_redirect(conn, k_uid)
            state = redirect[0] if redirect else "MISSING_OR_MERGED"
            change = {"k_uid": k_uid, "state": state}
            if redirect and redirect[1]:
                change["merged_into"] = redirect[1]
                change["merged_into_slug"] = redirect[2]
            changes.append(change)
            continue
        rev_oid = str((signature or {}).get("rev_oid") or "") if isinstance(
            signature, dict
        ) else ""
        if rev_oid and str(row["head_rev_oid"]) != rev_oid:
            changes.append(
                {
                    "k_uid": k_uid,
                    "k_slug": str(row["k_slug"]),
                    "state": "SUSPECT",
                }
            )
    return changes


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
    bound = _bound_entries(conn, topic_id, entry)
    if not advanced and not bound and not unverified:
        return None
    item = {
        "kind": "topic",
        "topic_id": topic_id,
        "state": "ADVANCED",
        "from": from_head,
        "to": current_head,
        "active": active,
        "unverified": unverified,
    }
    if bound:
        item["bound"] = bound
    return item


def _knowledge_item(conn, k_uid: str, entry: dict):
    active = bool(entry.get("active"))
    unverified = bool(entry.get("unverified"))
    redirect = _knowledge_redirect(conn, k_uid)
    if redirect is not None:
        state, merged_into, merged_slug = redirect
        item = {
            "kind": "knowledge",
            "k_uid": k_uid,
            "state": state,
            "active": active,
            "unverified": unverified,
        }
        if merged_into:
            item["merged_into"] = merged_into
            item["merged_into_slug"] = merged_slug
        return item
    row = conn.execute(
        "SELECT head_rev_oid, k_slug, md_sha256 FROM knowledge_docs WHERE k_uid=?",
        (k_uid,),
    ).fetchone()
    from_oid = str(entry.get("head_rev_oid") or "")
    current_oid = str(row["head_rev_oid"])
    advanced = current_oid != from_oid or not probe_sha_match(
        entry.get("base_sha"), row["md_sha256"]
    )
    known = entry.get("known_extensions")
    known_set = (
        {str(uid) for uid in known if _ID_KUID_RE.fullmatch(str(uid))}
        if isinstance(known, list) else set()
    )
    incoming = conn.execute(
        "SELECT src_k_uid FROM knowledge_edges"
        " WHERE dst_k_uid=? AND rel_type='extends' ORDER BY src_k_uid",
        (k_uid,),
    ).fetchall()
    new_extensions = [
        str(source[0])
        for source in incoming
        if str(source[0]) != k_uid
        and _ID_KUID_RE.fullmatch(str(source[0])) is not None
        and str(source[0]) not in known_set
    ]
    if not advanced and not new_extensions and not unverified:
        return None
    item = {
        "kind": "knowledge",
        "k_uid": k_uid,
        "k_slug": _safe(row["k_slug"], _ID_TOPIC_RE),
        "state": "ADVANCED",
        "from": from_oid,
        "to": current_oid,
        "active": active,
        "unverified": unverified,
    }
    if new_extensions:
        item["new_extensions"] = new_extensions
    return item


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
            knowledge = watermark.get("knowledge")
            if isinstance(knowledge, dict):
                for k_uid, entry in knowledge.items():
                    k_uid = _safe(k_uid, _ID_KUID_RE)
                    if not k_uid or not isinstance(entry, dict):
                        continue
                    item = _knowledge_item(conn, k_uid, entry)
                    if item is not None:
                        items.append(item)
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
        return f"{topic_id} missing/merged -> td match --recent; remount only if resuming"
    from_head = _safe(item.get("from"), _ID_HOP_RE)
    to_head = _safe(item.get("to"), _ID_HOP_RE)
    if item.get("unverified"):
        line = f"{topic_id} unverified -> td use {topic_id} --trace auto"
    else:
        line = (
            f"{topic_id} advanced {from_head}->{to_head}"
            f" -> td use {topic_id} --trace auto"
        )
    for change in item.get("bound") or []:
        if not isinstance(change, dict):
            continue
        uid = _safe(change.get("k_uid"), _ID_KUID_RE)
        slug = _safe(change.get("k_slug"), _ID_TOPIC_RE)
        label = slug or (uid[:8] if uid else "")
        if not label:
            continue
        state = str(change.get("state") or "SUSPECT")
        if state == "SUSPECT":
            line += (
                f"; bound_knowledge {label} suspect"
                f" -> td use {topic_id} --knowledge outline"
            )
        elif state in ("MERGED", "DELETED", "UNBOUND", "MISSING_OR_MERGED"):
            line += f"; bound_knowledge {label} {state.lower()}"
    return line


def _knowledge_line(item: dict) -> str:
    uid = _safe(item.get("k_uid"), _ID_KUID_RE)
    slug = _safe(item.get("k_slug"), _ID_TOPIC_RE)
    label = slug or (uid[:8] if uid else "")
    if not label:
        return ""
    state = str(item.get("state") or "")
    if state in ("MERGED", "DELETED", "MISSING_OR_MERGED"):
        if state == "MERGED":
            target_slug = _safe(item.get("merged_into_slug"), _ID_TOPIC_RE)
            target_uid = _safe(item.get("merged_into"), _ID_KUID_RE)
            target = target_slug or (target_uid[:8] if target_uid else "")
            if target:
                return f"{label} merged->{target} -> td k use {target}"
            return f"{label} merged -> td k match"
        return f"{label} {state.lower()} -> remount only if resuming"
    line = f"{label} unverified -> td k use {label}" if item.get("unverified") \
        else f"{label} advanced -> td k use {label}"
    for uid_value in item.get("new_extensions") or []:
        source = _safe(uid_value, _ID_KUID_RE)
        if source:
            line += f"; new companion {source[:8]}"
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
        elif item.get("kind") == "knowledge":
            line = _knowledge_line(item)
        else:
            line = ""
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


# ---------- 子命令 ----------


def _read_stdin_json(args) -> dict:
    if not getattr(args, "stdin", False):
        return {}
    try:
        data = json.loads(sys.stdin.read() or "{}")
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _resolve_session_client(args, data: dict) -> tuple:
    session = str(
        getattr(args, "session_id", None)
        or data.get("session_id")
        or data.get("sessionId")
        or os.environ.get("TOPICDOCK_SESSION_ID")
        or ""
    )
    client = str(
        getattr(args, "client", None)
        or data.get("client")
        or os.environ.get("TOPICDOCK_CLIENT")
        or "generic"
    )
    return session, client


def _cmd_session_start(args) -> None:
    data = _read_stdin_json(args)
    session, client = _resolve_session_client(args, data)
    env_file = str(
        getattr(args, "env_file", None) or os.environ.get("TRAE_ENV_FILE") or ""
    )
    shell = str(getattr(args, "shell", None) or ("powershell" if os.name == "nt" else "posix"))
    if session and env_file:
        try:
            target = Path(env_file)
            target.parent.mkdir(parents=True, exist_ok=True)
            needs_newline = False
            if target.is_file():
                try:
                    existing = target.read_text(encoding="utf-8")
                    needs_newline = bool(existing) and not existing.endswith("\n")
                except (OSError, UnicodeDecodeError):
                    needs_newline = False
            # `$TRAE_ENV_FILE` 是同一会话内多个 SessionStart 钩子共享的环境文件：
            # 追加写入，保留其他钩子已写入的 export；仅在既有内容缺尾换行时补一行。
            with target.open("a", encoding="utf-8") as handle:
                if needs_newline:
                    handle.write("\n")
                handle.write(env_file_text(session, client, shell))
        except (OSError, ValueError):
            pass
    try:
        _gc_watermarks()
    except BaseException:
        pass


def _cmd_prompt_submit(args) -> None:
    data = _read_stdin_json(args)
    session, client = _resolve_session_client(args, data)
    if not session:
        return
    watermark = _load_watermark(client, session)
    if watermark is None:
        return
    result = probe_watermark(watermark)
    pointer = render_pointer(result)
    if not pointer:
        return
    payload = {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": pointer,
        }
    }
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")


def _cmd_probe(args) -> None:
    data = _read_stdin_json(args)
    session, client = _resolve_session_client(args, data)
    if not session:
        return
    watermark = _load_watermark(client, session)
    if watermark is None:
        return
    result = probe_watermark(watermark)
    output_format = str(getattr(args, "format", None) or "")
    if not output_format:
        output_format = "json" if getattr(args, "json", False) else "pointer"
    if output_format == "json":
        sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
        return
    pointer = render_pointer(result)
    if pointer:
        sys.stdout.write(pointer + "\n")


def _gc_watermarks() -> dict:
    """与引擎同口径的白名单 GC（本脚本独立实现，不导入引擎）。"""
    wm_root = resolve_watermark_dir()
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


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="topicdock_hook", description="TopicDock lock-free sync hook / probe"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    start = subparsers.add_parser("session-start", help="write TRAE session env file")
    start.add_argument("--session-id", dest="session_id", default=None)
    start.add_argument("--client", default=None)
    start.add_argument("--env-file", dest="env_file", default=None)
    start.add_argument("--shell", choices=("posix", "powershell"), default=None)
    start.add_argument("--stdin", action="store_true")
    start.set_defaults(handler=_cmd_session_start)
    prompt = subparsers.add_parser("prompt-submit", help="TRAE UserPromptSubmit hook")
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
    probe.set_defaults(handler=_cmd_probe)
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
