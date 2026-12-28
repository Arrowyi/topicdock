# ---------- stop-guard: 文本/计时/水位解析 ----------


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



# ---------- stop-guard: 救援文本 ----------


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


# ---------- 子命令 ----------



def _cmd_session_start(args) -> None:
    data = _read_stdin_json(args)
    session, client = _resolve_session_client(args, data)
    adapter = get_host_adapter(client)
    if not adapter.accepts_host("session-start", data, os.environ):
        return
    json_env = adapter.session_start_env_action(session, args, os.environ)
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
    adapter = get_host_adapter(client)
    if not adapter.accepts_host("prompt-submit", data, os.environ):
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
    adapter = get_host_adapter(client)
    if not adapter.accepts_host("probe", data, os.environ):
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
    adapter = get_host_adapter(client)
    if _kill_switch_active():
        return
    if not adapter.accepts_host("before-prompt", data, os.environ):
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
    adapter = get_host_adapter(client)
    if _kill_switch_active():
        return
    if not adapter.accepts_host("post-tool-use", data, os.environ):
        return
    if not session:
        return
    guard_path = _guard_file_path(client, session)
    emit_payload = None
    with _GuardLockContext(guard_path) as locked:
        if not locked:
            return
        guard = _load_guard(guard_path)
        guard["turn_tool_calls"] = _to_int(guard.get("turn_tool_calls"), 0) + 1
        signal = adapter.classify_tool(data)
        if signal.is_edit:
            guard["turn_files_changed"] = (
                _to_int(guard.get("turn_files_changed"), 0) + 1
            )
            guard["cumulative_files_changed"] = (
                _to_int(guard.get("cumulative_files_changed"), 0) + 1
            )
        emit_payload = adapter.observe_tool_after_count(signal, data, guard)
        saved = _try_save_guard(guard_path, guard)
    if emit_payload and saved:
        _write_json_line(emit_payload)


def _cmd_after_response(args) -> None:
    data = _read_stdin_json(args)
    session, client = _resolve_session_client(args, data)
    adapter = get_host_adapter(client)
    if _kill_switch_active():
        return
    if not adapter.accepts_host("after-response", data, os.environ):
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
    adapter = get_host_adapter(client)
    # ---- pre-checks (before Phase A) ----
    if _kill_switch_active():
        return
    if not adapter.accepts_host("stop-check", data, os.environ):
        return
    if not session:
        return
    if _is_subagent_payload(data):
        return
    if adapter.should_skip_stop(data):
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
        effective_stop_followup = adapter.is_stop_followup(data, guard)
        text = adapter.extract_response_text(data, guard)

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
            telemetry = adapter.extract_stop_telemetry(data)
            if telemetry is not None:
                stdin_files, stdin_tools = telemetry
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
        if (
            adapter.is_anchor_propagation_unproven(guard)
            and _ANCHOR_RE.search(text or "")
        ):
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
                _write_json_line(adapter.format_stop_rescue(prompt_text))
                return
            if guard != before:
                _try_save_guard(guard_path, guard)
            noop = adapter.format_stop_noop()
            if noop is not None:
                _write_json_line(noop)
            return

        # SCENARIO 2: unmounted + propagation proven
        propagation_proven = adapter.is_propagation_proven(guard, watermark)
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
            _write_json_line(
                adapter.format_stop_rescue(_rescue_prompt("extreme", ""))
            )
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
            noop = adapter.format_stop_noop()
            if noop is not None:
                _write_json_line(noop)
            return
        if guard != before:
            _try_save_guard(guard_path, guard)
        noop = adapter.format_stop_noop()
        if noop is not None:
            _write_json_line(noop)
