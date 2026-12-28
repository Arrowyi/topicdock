# ---------- CLI ----------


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
