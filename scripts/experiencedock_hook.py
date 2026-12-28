#!/usr/bin/env python3
"""ExperienceDock 独立只读探针钩子（design C4/F2/AC7/AC10）。

单文件、仅标准库、Python ≥ 3.9、不导入任何引擎模块。两个子命令：

- `session-start`：返回 0 字节、exit 0（TRAE SessionStart）。
- `prompt-submit`：读取 stdin JSON（宽容 `prompt`/`user_prompt`/`message`、
  `cwd`/`working_directory`），剥离 `[TopicDock sync]` 与 `[ExperienceDock]`
  指针块，纯 `mode=ro` 查询 `.ed/experiencedock.db` 的 `triggers` 表并按
  当日 UTC 过滤（与 `query._ed_trigger_row_eligible` 同语义），核对磁盘
  `(mtime_ns, size)` 无漂移后输出 ≤400 字符的纯 ID+标题指针块。

安全包络：不创建 DB、不锁（`mode=ro` + `query_only=ON`）、不写任何文件（除
显式 `EXPERIENCEDOCK_HOOK_DEBUG=1` 时的无正文诊断行）；整体自限超时 ≤400 ms
并配套 stdin 读取截止时间；任意 `BaseException` 一律 fail-open exit 0、0 字节。
"""

from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timedelta
import re
import select
import signal
import sqlite3
import sys
import time
from pathlib import Path

_HOOK_DEADLINE_MS = 400
_READ_BUDGET_MS = 300
_POINTER_MAX_CHARS = 400
_DEBUG_MAX_LINES = 50
_DEBUG_ENV = "EXPERIENCEDOCK_HOOK_DEBUG"
_STORE_ENV = "EXPERIENCEDOCK_DIR"

_ED_BLOCK_MARKER = "[ExperienceDock]"
_ED_BLOCK_END = "[/ExperienceDock]"
_TD_BLOCK_MARKER = "[TopicDock sync]"

_DOC_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_ASCII_WORD_RE = re.compile(r"[a-z0-9]+")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_TSYNC_LINE_RE = re.compile(r"^[^\S\r\n]*\[TopicDock sync\].*$", re.MULTILINE)
_ED_BLOCK_RE = re.compile(r"\[ExperienceDock\].*?\[/ExperienceDock\]", re.DOTALL)
_ED_STRAY_LINE_RE = re.compile(
    r"^[^\S\r\n]*\[/?ExperienceDock\].*$", re.MULTILINE
)
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")

# 客户端输出信封映射（client → 信封格式；未列出的客户端 → 裸指针文本）。
_CLIENT_OUTPUT_FORMATS = {
    "trae": "hookSpecificOutput",
    "trae-cn": "hookSpecificOutput",
}
_DEFAULT_OUTPUT_FORMAT = "pointer"


class _HookTimeout(TimeoutError):
    """自限超时信号：由 BaseException 兜底转为 exit 0 / 0 字节。"""


# ---------- 指针块剥离与字段读取 ----------


def strip_pointer_blocks(text: str) -> str:
    """剥离 `[ExperienceDock]` 块与 `[TopicDock sync]` 行（两产品对称过滤）。"""
    if not isinstance(text, str):
        return ""
    cleaned = _ED_BLOCK_RE.sub(" ", text)
    cleaned = _TSYNC_LINE_RE.sub(" ", cleaned)
    cleaned = _ED_STRAY_LINE_RE.sub(" ", cleaned)
    return cleaned


def _first_string(data: dict, keys) -> str:
    for key in keys:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def extract_prompt(data: dict) -> str:
    return _first_string(data, ("prompt", "user_prompt", "message"))


def extract_cwd(data: dict) -> str:
    value = _first_string(data, ("cwd", "working_directory"))
    if value:
        return value
    try:
        return os.getcwd()
    except OSError:
        return ""


def resolve_store_dir(explicit=None) -> Path:
    """`--store-dir` > `$EXPERIENCEDOCK_DIR` > `~/.experiencedock/`。"""
    if explicit is not None and str(explicit).strip():
        return Path(explicit).expanduser().resolve()
    env_value = os.environ.get(_STORE_ENV) or ""
    if env_value.strip():
        return Path(env_value).expanduser().resolve()
    return (Path.home() / ".experiencedock").expanduser().resolve()


def resolve_state_dir() -> Path:
    """`${XDG_STATE_HOME:-~/.local/share}/experiencedock`（诊断日志用）。"""
    base = os.environ.get("XDG_STATE_HOME") or ""
    root = Path(base).expanduser() if base else Path.home() / ".local" / "share"
    return root / "experiencedock"


# ---------- 超时与有界 stdin ----------


def _on_alarm(signum, frame):  # pragma: no cover - signal handler
    raise _HookTimeout("experiencedock hook deadline exceeded")


def _install_deadline_alarm() -> None:
    if not hasattr(signal, "SIGALRM") or not hasattr(signal, "setitimer"):
        return
    try:
        signal.signal(signal.SIGALRM, _on_alarm)
        signal.setitimer(signal.ITIMER_REAL, _HOOK_DEADLINE_MS / 1000.0)
    except (OSError, ValueError, RuntimeError):
        pass


def _clear_deadline_alarm() -> None:
    if not hasattr(signal, "SIGALRM") or not hasattr(signal, "setitimer"):
        return
    try:
        signal.setitimer(signal.ITIMER_REAL, 0)
    except (OSError, ValueError, RuntimeError):
        pass


def _read_stdin_bounded(deadline: float):
    """在截止时间前读到 EOF；超时 / 失败返回 None（fail-open 0 字节）。"""
    try:
        fd = sys.stdin.fileno()
    except (AttributeError, OSError, ValueError):
        return None
    if os.name == "nt":  # pragma: no cover - Windows 无 select 管道语义
        try:
            return sys.stdin.read()
        except BaseException:
            return None
    chunks = []
    total = 0
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                ready, _, _ = select.select([fd], [], [], min(remaining, 0.05))
            except (OSError, ValueError):
                return None
            if not ready:
                continue
            data = os.read(fd, 65536)
            if not data:
                break
            chunks.append(data)
            total += len(data)
            if total > 1048576:
                return None
        return b"".join(chunks).decode("utf-8")
    except BaseException:
        return None


# ---------- 规范仓库身份（纯 Python `.git` 解析） ----------


def _normalize_repo_url(url: str, fallback_name: str = "") -> str:
    """把 origin URL 规范化为小写 `<host>/<owner>/<repo>`；无 origin 用 local/<name>。"""
    text = str(url or "").strip().strip('"').strip("'")
    if not text:
        return f"local/{fallback_name}".lower() if fallback_name else ""
    host = ""
    path = ""
    if "://" in text:
        scheme, _, rest = text.partition("://")
        rest = rest.split("#", 1)[0].split("?", 1)[0]
        if "@" in rest.split("/", 1)[0]:
            rest = rest.split("@", 1)[1]
        head, _, tail = rest.partition("/")
        if ":" in head:
            head = head.split(":", 1)[0]
        host = head
        path = tail
    else:
        scp = re.match(r"^(?:[^/@:]+@)?([^/:]+):(.+)$", text)
        if scp is not None and "/" in scp.group(2):
            host = scp.group(1)
            path = scp.group(2)
        elif text.startswith("/") or text.startswith("."):
            return f"local/{fallback_name}".lower() if fallback_name else ""
        else:
            head, _, tail = text.partition("/")
            if "." in head and tail:
                host = head
                path = tail
            else:
                return f"local/{fallback_name}".lower() if fallback_name else ""
    path = path.strip("/")
    if path.lower().endswith(".git"):
        path = path[:-4]
    path = path.strip("/")
    host = host.strip().lower()
    path = path.lower()
    if not path:
        return f"local/{fallback_name}".lower() if fallback_name else ""
    if not host:
        return f"local/{fallback_name or path.split('/')[-1]}".lower()
    return f"{host}/{path}"


def _parse_origin_url(config_path: Path) -> str:
    try:
        text = config_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    in_origin = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            in_origin = bool(
                re.fullmatch(r'remote\s+"origin"', section, re.IGNORECASE)
            )
            continue
        if not in_origin or "=" not in line:
            continue
        key, _, value = line.partition("=")
        if key.strip().lower() != "url":
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        if value:
            return value
    return ""


def _resolve_git_config(toplevel: Path, git_entry: Path, gitdir: Path) -> Path:
    candidates = [gitdir / "config"]
    commondir = gitdir / "commondir"
    if commondir.is_file():
        try:
            raw = commondir.read_text(encoding="utf-8", errors="replace").strip()
            if raw:
                common = Path(raw)
                if not common.is_absolute():
                    common = (gitdir / common).resolve()
                candidates.append(common / "config")
        except OSError:
            pass
    if git_entry.is_dir():
        candidates.append(git_entry / "config")
    candidates.append(toplevel / ".git" / "config")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]


def canonical_repo_identity(cwd) -> str:
    """从 cwd 向上找 `.git`（目录或 worktree `gitdir:` 文件）；无仓库或顶层等于
    `$HOME` 返回 None（调用方据此拒绝一切 `repo:*` 匹配）。"""
    if not cwd:
        return None
    try:
        current = Path(cwd).expanduser().resolve()
    except (OSError, RuntimeError):
        return None
    if current.is_file():
        current = current.parent
    toplevel = None
    git_entry = None
    gitdir = None
    for candidate in (current, *current.parents):
        entry = candidate / ".git"
        try:
            if entry.is_dir():
                toplevel = candidate
                git_entry = entry
                gitdir = entry
                break
            if entry.is_file():
                toplevel = candidate
                git_entry = entry
                try:
                    first = entry.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    return None
                match = re.match(r"^gitdir:\s*(.+)$", first)
                if match is None:
                    return None
                raw = match.group(1).strip()
                resolved = Path(raw)
                if not resolved.is_absolute():
                    resolved = (candidate / resolved).resolve()
                gitdir = resolved
                break
        except OSError:
            continue
    if toplevel is None or gitdir is None:
        return None
    try:
        home = Path.home().expanduser().resolve()
    except (OSError, RuntimeError):
        home = None
    try:
        top_resolved = toplevel.resolve()
    except (OSError, RuntimeError):
        top_resolved = toplevel
    if home is not None and top_resolved == home:
        return None
    config_path = _resolve_git_config(toplevel, git_entry, gitdir)
    origin = _parse_origin_url(config_path)
    if not origin:
        try:
            name = top_resolved.name
        except (OSError, AttributeError):
            name = ""
        return f"local/{name}".lower() if name else None
    return _normalize_repo_url(origin, top_resolved.name) or None


# ---------- 触发器资格谓词（与 `query._ed_trigger_row_eligible` 同语义） ----------


def _review_due(updated_at, review_days, today: str) -> bool:
    if review_days is None or isinstance(review_days, bool):
        return False
    if re.fullmatch(r"[0-9]+", str(review_days)) is None:
        return False
    try:
        days = int(review_days)
        base = datetime.strptime(str(updated_at), "%Y-%m-%d").date()
        reference = datetime.strptime(str(today), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return False
    return (base + timedelta(days=days)) < reference


def row_eligible(row: dict, today: str) -> bool:
    """查询当日的资格谓词（active + normal + 未归档 + 未过期 + 工程课 review_due 排除）。"""
    if not isinstance(row, dict):
        return False
    if row.get("status") != "active":
        return False
    if row.get("sensitivity") != "normal":
        return False
    if row.get("doc_status") == "archived":
        return False
    valid_until = row.get("valid_until")
    if valid_until is not None and str(valid_until) < today:
        return False
    if row.get("kind") == "lesson" and row.get("domain") == "engineering":
        review_days = row.get("review_days")
        if review_days is not None and _review_due(
            row.get("updated_at", ""), review_days, today
        ):
            return False
    return True


# 契约别名（测试/文档命名面）
_hook_row_eligible = row_eligible
ed_row_eligible = row_eligible


# ---------- 匹配与指针渲染 ----------


def _scope_allows(scopes, identity) -> bool:
    if not isinstance(scopes, list):
        return False
    repo_scopes = []
    for scope in scopes:
        if not isinstance(scope, str):
            continue
        text = scope.strip().lower()
        if text.startswith("repo:"):
            repo_scopes.append(text[len("repo:"):].strip())
    if not repo_scopes:
        return True
    if not identity:
        return False
    for scope in repo_scopes:
        normalized = _normalize_repo_url(scope, "")
        if not normalized:
            normalized = scope.strip("/").lower()
            if normalized.endswith(".git"):
                normalized = normalized[:-4]
        if normalized and normalized == identity:
            return True
    return False


def _field_matches(field_text, prompt_lower: str, prompt_tokens: set,
                   prompt_cjk_terms: set) -> bool:
    text = str(field_text or "").strip().lower()
    if not text:
        return False
    for token in _ASCII_WORD_RE.findall(text):
        if len(token) >= 2 and token in prompt_tokens:
            return True
    for run in _CJK_RUN_RE.findall(text):
        if len(run) >= 2 and run in prompt_lower:
            return True
    for term in prompt_cjk_terms:
        if len(term) >= 2 and term in text:
            return True
    return False


def _row_matches_prompt(row: dict, prompt_lower: str, prompt_tokens: set,
                        prompt_cjk_terms: set) -> bool:
    for alias in row.get("aliases") or []:
        if _field_matches(alias, prompt_lower, prompt_tokens, prompt_cjk_terms):
            return True
    if _field_matches(row.get("key", ""), prompt_lower, prompt_tokens, prompt_cjk_terms):
        return True
    if _field_matches(row.get("title", ""), prompt_lower, prompt_tokens, prompt_cjk_terms):
        return True
    return False


def _sanitize_title(value) -> str:
    text = _CONTROL_RE.sub(" ", str(value or ""))
    return re.sub(r"\s+", " ", text).strip()


def render_pointer(entries) -> str:
    """渲染 ≤400 字符纯 ID+标题指针块；无条目返回空串。"""
    if not entries:
        return ""
    header = _ED_BLOCK_MARKER
    footer = _ED_BLOCK_END
    hint = "hint: experiencedock show <id>"

    def build(lines) -> str:
        return "\n".join([header, *lines, hint, footer])

    lines = []
    for doc_id, title in entries:
        if not isinstance(doc_id, str) or _DOC_ID_RE.fullmatch(doc_id) is None:
            continue
        safe_title = _sanitize_title(title)
        line = f"- {doc_id} — {safe_title}" if safe_title else f"- {doc_id}"
        candidate = build(lines + [line])
        if len(candidate) <= _POINTER_MAX_CHARS:
            lines.append(line)
            continue
        if not lines and safe_title:
            # 首条超长时仅截断标题以守住 400 字符上限
            prefix = f"- {doc_id} — "
            room = _POINTER_MAX_CHARS - len(build([prefix]))
            if room > 0:
                lines.append((prefix + safe_title)[: room - len(prefix)])
    if not lines:
        return ""
    rendered = build(lines)
    if len(rendered) > _POINTER_MAX_CHARS:  # pragma: no cover - defensive
        return ""
    return rendered


# ---------- 诊断日志（仅键名，零正文） ----------


def _debug_enabled() -> bool:
    return os.environ.get(_DEBUG_ENV) == "1"


def _write_debug_log(record: dict, started: float) -> None:
    try:
        payload = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "client": str(record.get("client") or "generic"),
            "event": str(record.get("event") or "prompt-submit"),
            "stdin_top_keys": list(record.get("stdin_top_keys") or []),
            "hit_keys": list(record.get("hit_keys") or []),
            "hit_count": int(record.get("hit_count") or 0),
            "elapsed_ms": int(round((time.monotonic() - started) * 1000)),
        }
        path = resolve_state_dir() / "hook-debug.jsonl"
        lines = []
        try:
            if path.is_file():
                lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            lines = []
        lines.append(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        lines = lines[-_DEBUG_MAX_LINES:]
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(tmp_path, path)
    except BaseException:
        pass


# ---------- 只读探针 ----------


def _pending_ops_present(undo_dir: Path) -> bool:
    try:
        if not undo_dir.exists():
            return False
        for path in undo_dir.iterdir():
            if path.name == "purge-pending.json" or path.name.endswith(
                "-pending.json"
            ):
                return True
        return False
    except OSError:
        return True  # 无法确认清净 -> fail-closed


def _load_triggers(db_path: Path):
    uri = db_path.resolve().as_uri() + "?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True, timeout=0.05)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA busy_timeout = 50")
        trigger_rows = conn.execute(
            "SELECT kind, doc_id, key, when_cond, domain, doc_status, status,"
            " sensitivity, freshness, review_days, valid_until, updated_at,"
            " title, aliases, scopes FROM triggers"
            " WHERE status = 'active' AND sensitivity = 'normal'"
            " AND doc_status != 'archived'"
        ).fetchall()
        docs_rows = conn.execute(
            "SELECT kind, doc_id, mtime_ns, size FROM docs"
        ).fetchall()
        return trigger_rows, docs_rows
    finally:
        conn.close()


def probe_prompt(store_dir: Path, prompt: str, cwd: str):
    """返回 `(pointer, hit_keys, hit_count)`；任何异常由调用方兜底。"""
    stripped = strip_pointer_blocks(prompt)
    if not stripped.strip():
        return "", [], 0
    marker = store_dir / ".ed" / "store.json"
    if not marker.is_file():
        return "", [], 0
    if _pending_ops_present(store_dir / ".ed" / "undo"):
        return "", [], 0
    db_path = store_dir / ".ed" / "experiencedock.db"
    if not db_path.is_file():
        return "", [], 0
    try:
        trigger_rows, docs_rows = _load_triggers(db_path)
    except (sqlite3.Error, OSError, ValueError):
        return "", [], 0
    identity = canonical_repo_identity(cwd)
    today = time.strftime("%Y-%m-%d", time.gmtime())
    prompt_lower = stripped.lower()
    prompt_tokens = set(_ASCII_WORD_RE.findall(prompt_lower))
    prompt_cjk_terms = set()
    for run in _CJK_RUN_RE.findall(prompt_lower):
        if len(run) >= 2:
            prompt_cjk_terms.add(run)
        for index in range(len(run) - 1):
            prompt_cjk_terms.add(run[index : index + 2])
    docs_stats = {}
    for row in docs_rows:
        docs_stats[(row["kind"], row["doc_id"])] = (
            int(row["mtime_ns"]),
            int(row["size"]),
        )
    hits = {}
    doc_keys = {}
    for raw_row in trigger_rows:
        row = dict(raw_row)
        doc_id = row.get("doc_id")
        kind = row.get("kind")
        if kind not in ("entity", "lesson") or not isinstance(doc_id, str):
            continue
        if _DOC_ID_RE.fullmatch(doc_id) is None:
            continue
        if not row_eligible(row, today):
            continue
        try:
            aliases = json.loads(row["aliases"]) if row.get("aliases") else []
            scopes = json.loads(row["scopes"]) if row.get("scopes") else []
        except (TypeError, ValueError):
            continue
        if not isinstance(aliases, list) or not isinstance(scopes, list):
            continue
        if not _scope_allows(scopes, identity):
            continue
        row["aliases"] = aliases
        if not _row_matches_prompt(
            row, prompt_lower, prompt_tokens, prompt_cjk_terms
        ):
            continue
        key = (kind, doc_id)
        hits.setdefault(key, _sanitize_title(row.get("title", "")))
        if row.get("key"):
            doc_keys.setdefault(key, set()).add(str(row["key"]))
    if not hits:
        return "", [], 0
    verified = []
    hit_keys_set = set()
    for (kind, doc_id), title in sorted(hits.items()):
        cached = docs_stats.get((kind, doc_id))
        if cached is None:
            continue
        directory = store_dir / ("entities" if kind == "entity" else "lessons")
        path = directory / f"{doc_id}.md"
        try:
            stat = path.stat()
        except OSError:
            continue
        if (stat.st_mtime_ns, stat.st_size) != cached:
            continue  # 磁盘漂移（外部手改）-> 丢弃该文档全部命中
        verified.append((doc_id, title))
        hit_keys_set.add(doc_id)
        hit_keys_set.update(doc_keys.get((kind, doc_id), set()))
    if not verified:
        return "", [], 0
    hit_keys = sorted(hit_keys_set)
    pointer = render_pointer(verified)
    if not pointer:
        return "", [], 0
    return pointer, hit_keys, len(verified)


# ---------- 子命令 ----------


def _cmd_session_start(args, started) -> None:
    """TRAE SessionStart：0 字节、exit 0（无状态写入）。"""
    return None


def _cmd_prompt_submit(args, started) -> None:
    debug = _debug_enabled()
    record = {
        "client": getattr(args, "client", None) or "generic",
        "event": "prompt-submit",
        "stdin_top_keys": [],
        "hit_keys": [],
        "hit_count": 0,
    }
    try:
        if not getattr(args, "stdin", False):
            return
        read_deadline = min(
            started + _READ_BUDGET_MS / 1000.0,
            started + (_HOOK_DEADLINE_MS - 40) / 1000.0,
        )
        raw = _read_stdin_bounded(read_deadline)
        if raw is None:
            return
        if not raw.strip():
            return
        try:
            data = json.loads(raw)
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        record["stdin_top_keys"] = sorted(str(key) for key in data.keys())
        prompt = extract_prompt(data)
        if not prompt:
            return
        cwd = extract_cwd(data)
        store_dir = resolve_store_dir(getattr(args, "store_dir", None))
        pointer, hit_keys, hit_count = probe_prompt(store_dir, prompt, cwd)
        record["hit_keys"] = hit_keys
        record["hit_count"] = hit_count
        if pointer:
            client = str(getattr(args, "client", None) or "").strip().lower()
            output_format = _CLIENT_OUTPUT_FORMATS.get(
                client, _DEFAULT_OUTPUT_FORMAT
            )
            if output_format == "hookSpecificOutput":
                payload = {
                    "hookSpecificOutput": {
                        "hookEventName": "UserPromptSubmit",
                        "additionalContext": pointer,
                    }
                }
                sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
            else:
                sys.stdout.write(pointer)
            try:
                sys.stdout.flush()
            except BaseException:
                pass
    finally:
        if debug:
            _write_debug_log(record, started)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="experiencedock_hook",
        description="ExperienceDock lock-free read-only prompt hook",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    for name in ("session-start", "prompt-submit"):
        sub = subparsers.add_parser(name)
        sub.add_argument("--client", default=None)
        sub.add_argument("--stdin", action="store_true")
        sub.add_argument("--store-dir", dest="store_dir", default=None)
        sub.add_argument("--managed-by", dest="managed_by", default=None)
        sub.set_defaults(
            handler=_cmd_session_start if name == "session-start" else _cmd_prompt_submit
        )
    return parser


def _strip_managed_by(argv: list) -> list:
    """兼容 topicdock 钩子的 `--managed-by <label>` / `--managed-by=<label>` 形态。"""
    out = []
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


def _run(argv: list, started: float) -> int:
    try:
        args = _build_parser().parse_args(_strip_managed_by(argv))
    except SystemExit:
        return 0
    handler = getattr(args, "handler", None)
    if handler is None:
        return 0
    handler(args, started)
    return 0


def main(argv=None) -> int:
    """永远 exit 0（BaseException 兜底）且默认 0 字节输出。"""
    started = time.monotonic()
    _install_deadline_alarm()
    try:
        arguments = list(sys.argv[1:] if argv is None else argv)
        return _run(arguments, started)
    except BaseException:
        return 0
    finally:
        _clear_deadline_alarm()


if __name__ == "__main__":
    sys.exit(main())
