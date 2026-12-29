# ---------- 环境文件写入（`_ps_quote` 由拼接的 launcher 切片提供） ----------

from abc import ABC


def _posix_quote(value: str) -> str:
    return '"' + (
        str(value).replace("\\", "\\\\").replace('"', '\\"')
        .replace("$", "\\$").replace("`", "\\`")
    ) + '"'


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


# ---------- stop-guard: 开关与宿主判别 ----------


def _kill_switch_active() -> bool:
    value = str(os.environ.get("TOPICDOCK_STOP_GUARD") or "").strip().lower()
    return value in ("0", "false", "off", "no")


def _env_present(env, name: str) -> bool:
    mapping = os.environ if env is None else env
    return bool(mapping.get(name))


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


def _claude_leak_env(env=None) -> bool:
    for name in (
        "CURSOR_VERSION", "CURSOR_PROJECT_DIR", "GROK_HOOK_EVENT",
        "GROK_SESSION_ID", "TRAE_PROJECT_DIR", "TRAE_ENV_FILE",
    ):
        if _env_present(env, name):
            return True
    return False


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


# ---------- 子命令 helpers（宿主 I/O 与会话解析） ----------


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
    adapter = get_host_adapter(client)
    session = adapter.resolve_session_id(args, data, os.environ)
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


# ---------- 宿主适配器：单一多态分发面（C5 HookHostAdapter） ----------


ToolSignal = namedtuple("ToolSignal", "name is_edit is_shell")


def _cursor_turn_tools_seen(guard: dict) -> bool:
    return (
        _to_int(guard.get("turn_seq"), 0) > 0
        or _to_int(guard.get("turn_tool_calls"), 0) > 0
        or _to_int(guard.get("cumulative_files_changed"), 0) > 0
        or bool(str(guard.get("cursor_mounted_topic") or ""))
        or bool(str(guard.get("cursor_head_hop") or ""))
        or bool(str(guard.get("cursor_base_sha") or ""))
        or _to_float(guard.get("cursor_last_save_at"), 0.0) > 0.0
        or bool(str(guard.get("cursor_last_response") or ""))
    )


class HookHostAdapter(ABC):
    """客户端宿主适配器：组合 ClientHookProtocol 协议数据，提供内核唯一分发面。"""

    def __init__(self, protocol, client=None) -> None:
        self.protocol = protocol
        self.client = str(protocol.name if client is None else client)

    def accepts_host(self, command: str, data: dict, env) -> bool:
        """stdin-first 宿主判别：被判别为其他宿主的导入载荷时响亮静默。"""
        return True

    def resolve_session_id(self, args, data: dict, env) -> str:
        """显式 flag → 协议 stdin 键 → 协议环境变量回落（Cursor 先
        `$CURSOR_CONVERSATION_ID` 再 `$TOPICDOCK_SESSION_ID`，其余客户端
        仅 `$TOPICDOCK_SESSION_ID`）。"""
        explicit = getattr(args, "session_id", None)
        if explicit:
            return str(explicit)
        for key in self.protocol.session_stdin_keys:
            value = data.get(key)
            if value:
                return str(value)
        for key in self.protocol.session_env_fallbacks:
            value = env.get(key)
            if value:
                return str(value)
        return ""

    def session_start_env_action(self, session_id: str, args, env):
        """投递会话身份：JSON stdout 模式返回待输出的载荷，file 模式写 env 文件。"""
        if self.protocol.env_delivery_mode == "json_stdout":
            if not session_id:
                return None
            return {
                "env": {
                    "TOPICDOCK_SESSION_ID": session_id,
                    "TOPICDOCK_CLIENT": self.protocol.name,
                }
            }
        env_file_var = self.protocol.env_file_var
        if not env_file_var:
            return None
        shell = str(
            getattr(args, "shell", None)
            or ("powershell" if os.name == "nt" else "posix")
        )
        explicit_env_file = getattr(args, "env_file", None)
        env_file = str(explicit_env_file or env.get(env_file_var) or "")
        if session_id and env_file:
            _append_env_file(env_file, session_id, self.client, shell)
        return None

    def classify_tool(self, data: dict):
        name = _tool_name(data)
        key = name.strip().lower()
        edit_tools = {
            tool.strip().lower() for tool in all_edit_tools(self.protocol.name)
        }
        return ToolSignal(
            name=name,
            is_edit=key in edit_tools or key == "apply_patch",
            is_shell=key == "shell",
        )

    def observe_tool_after_count(self, signal, data: dict, guard: dict):
        return None

    def extract_response_text(self, data: dict, guard: dict) -> str:
        for key in ("last_assistant_message", "response", "text", "message"):
            value = data.get(key)
            if isinstance(value, str) and value:
                return value
        return ""

    def should_skip_stop(self, data: dict) -> bool:
        return False

    def is_stop_followup(self, data: dict, guard: dict) -> bool:
        return _as_bool(data.get("stop_hook_active"))

    def extract_stop_telemetry(self, data: dict):
        return None

    def is_propagation_proven(self, guard: dict, watermark) -> bool:
        return _as_bool(guard.get("session_started"))

    def is_anchor_propagation_unproven(self, guard: dict) -> bool:
        return (
            not _as_bool(guard.get("session_started"))
            and _to_float(guard.get("cursor_last_save_at"), 0.0) == 0.0
        )

    def format_stop_rescue(self, prompt_text: str) -> dict:
        return {"decision": "block", "reason": prompt_text}

    def format_stop_noop(self):
        return None


class GenericHostAdapter(HookHostAdapter):
    """默认/未知客户端：全走基类通用行为。"""


class OpenCodeHostAdapter(HookHostAdapter):
    def extract_stop_telemetry(self, data: dict):
        return (
            max(0, _to_int(data.get("turn_files_changed"), 0)),
            max(0, _to_int(data.get("turn_tool_calls"), 0)),
        )

    def is_propagation_proven(self, guard: dict, watermark) -> bool:
        return True

    def is_anchor_propagation_unproven(self, guard: dict) -> bool:
        return False

    def format_stop_rescue(self, prompt_text: str) -> dict:
        return {
            "action": "resume",
            "reason": prompt_text,
            "description": "TopicDock stop-guard rescue",
        }

    def format_stop_noop(self):
        return {"action": "none", "reason": "", "description": ""}


class ClaudeHostAdapter(HookHostAdapter):
    def accepts_host(self, command: str, data: dict, env) -> bool:
        if command == "session-start":
            if _env_present(env, "GROK_HOOK_EVENT"):
                return False
            if not _env_present(env, "CLAUDE_ENV_FILE"):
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
            if _claude_leak_env(env):
                return False
            return True
        # probe / before-prompt / after-response: 泄漏载荷同样拒绝
        if _stdin_has_cursor_marker(data):
            return False
        if _claude_leak_env(env):
            return False
        return True


class TraeHostAdapter(HookHostAdapter):
    def is_stop_followup(self, data: dict, guard: dict) -> bool:
        return (
            super().is_stop_followup(data, guard)
            or _to_int(data.get("loop_count"), 0) > 0
        )


class TraeCnHostAdapter(TraeHostAdapter):
    """trae-cn 与 trae 行为一致，仅协议条目名不同。"""


class CursorHostAdapter(HookHostAdapter):
    def accepts_host(self, command: str, data: dict, env) -> bool:
        if "hookEventName" in data:
            return False
        if (
            _env_present(env, "GROK_HOOK_EVENT")
            or _env_present(env, "GROK_SESSION_ID")
        ) and "cursor_version" not in data:
            return False
        return True

    def observe_tool_after_count(self, signal, data: dict, guard: dict):
        if signal.is_shell:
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
        pending = str(guard.get("pending_nudge") or "")
        if pending:
            guard["pending_nudge"] = ""
            return {"additional_context": pending}
        return None

    def extract_response_text(self, data: dict, guard: dict) -> str:
        text = super().extract_response_text(data, guard)
        if text:
            return text
        return str(guard.get("cursor_last_response") or "")

    def should_skip_stop(self, data: dict) -> bool:
        return data.get("status") != "completed"

    def is_stop_followup(self, data: dict, guard: dict) -> bool:
        return (
            super().is_stop_followup(data, guard)
            or _as_bool(guard.get("is_stop_followup"))
        )

    def is_propagation_proven(self, guard: dict, watermark) -> bool:
        return _as_bool(guard.get("session_started")) or _cursor_turn_tools_seen(
            guard
        )

    def format_stop_rescue(self, prompt_text: str) -> dict:
        message = prompt_text
        if not message.startswith(_STOP_GUARD_SENTINEL):
            message = _STOP_GUARD_SENTINEL + " " + message
        return {"followup_message": message}


_ADAPTER_CLASSES = {
    "opencode": OpenCodeHostAdapter,
    "claude": ClaudeHostAdapter,
    "trae": TraeHostAdapter,
    "trae-cn": TraeCnHostAdapter,
    "cursor": CursorHostAdapter,
    "generic": GenericHostAdapter,
}


def get_host_adapter(client_key) -> HookHostAdapter:
    """按 client 名（忽略大小写/空白）取适配器；未知客户端回落 GenericHostAdapter。"""
    key = str(client_key or "").strip().lower()
    protocol = get_client_protocol(key)
    adapter_cls = _ADAPTER_CLASSES.get(protocol.name, GenericHostAdapter)
    return adapter_cls(protocol, client_key)
