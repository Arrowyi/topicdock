# ===================== knowledgedock L6: CLI（唯一入口分片，文件名序保证排最后） =====================


def _format_output(payload, as_json: bool) -> str:
    """`--json` 走 schema_version 化 JSON；人类模式用窄终端友好的短行布局。"""
    if as_json:
        return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    lines = [f"knowledgedock: {payload.get('status', 'OK')}"]
    if payload.get("error"):
        for error_line in _fold_line("  " + str(payload["error"])):
            lines.append(error_line)
    for key in (
        "store_root",
        "pointer",
        "source",
        "created",
        "already_initialized",
        "capture_id",
        "relpath",
        "target_slug",
        "target_k_uid",
        "created_stub",
        "doc_status",
        "effective_status",
        "pending_captures",
        "consumed_captures",
        "file_sha256",
        "undo_entry_id",
        "undo_state",
        "old_slug",
        "new_slug",
        "src_slug",
        "dst_slug",
        "book_id",
        "action",
        "category",
        "label",
        "legacy_slugs",
        "dry_run",
        "plan_token",
        "derived_sync_warning",
        "path",
        "url",
        "opened",
        "deleted",
        "clean",
        "hint",
        "docs_created",
        "books_created",
        "source_writes",
        "pending_ignored",
        "chapters",
        "images_embedded",
        "files_copied",
        "manifest_entries",
    ):
        if key in ("pending_captures", "file_sha256") and "body" in payload:
            continue
        if key in ("target_slug",) and "capture_id" not in payload:
            continue
        value = payload.get(key)
        if value is not None:
            lines.extend(_fold_line(f"  {key}: {value}"))
    if "slug" in payload and "body" not in payload:
        lines.append(f"  slug: {payload['slug']}")
    if payload.get("status") == "UNINITIALIZED_STORE":
        lines.append(f"  hint: {payload.get('hint', '')}")
        lines.append("  run: knowledgedock init --scope global|local")
    if payload.get("index_sync_deferred"):
        lines.append("  index_sync_deferred: true")
    if "mode" in payload:
        lines.append(f"  mode: {payload['mode']}")
        for kind in ("docs", "books", "captures"):
            counts = payload.get(kind)
            if isinstance(counts, dict):
                parts = " ".join(f"{key}={value}" for key, value in counts.items())
                lines.append(f"  {kind}: {parts}")
    results = payload.get("results")
    if isinstance(results, list):
        lines.append(
            f"  results: {len(results)} (epistemic_role="
            f"{payload.get('epistemic_role', '')})"
        )
        for index, card in enumerate(results, 1):
            lines.extend(
                _fold_line(
                    f"  {index}. [{card.get('kind')}] {card.get('slug')} — "
                    f"{card.get('title')} ({card.get('category')}, "
                    f"{card.get('status')}, score={card.get('score')})"
                )
            )
    items = payload.get("items")
    if isinstance(items, list):
        lines.append(f"  items: {len(items)}")
        for index, item in enumerate(items, 1):
            lines.extend(
                _fold_line(
                    f"  {index}. {item.get('slug')} — {item.get('title')} "
                    f"({item.get('category')}, {item.get('status')}, "
                    f"pending={item.get('pending_captures')})"
                )
            )
    books = payload.get("books")
    if isinstance(books, list) and books:
        lines.append(f"  books: {len(books)}")
        for book in books:
            lines.extend(
                _fold_line(
                    f"    - {book.get('book_id')} — {book.get('title')} "
                    f"({book.get('category')})"
                )
            )
    if "slug" in payload and "body" in payload:
        lines.append(f"  slug: {payload['slug']}")
        lines.append(f"  title: {payload.get('title', '')}")
        if payload.get("section"):
            lines.append(f"  section: {payload['section']}")
        lines.append(f"  file_sha256: {payload.get('file_sha256')}")
        lines.append(f"  pending_captures: {payload.get('pending_captures')}")
        lines.append(
            f"  book_neighbors: {len(payload.get('book_neighbors') or [])}"
        )
        lines.append("  ---")
        for body_line in str(payload.get("body", "")).splitlines():
            lines.extend(_fold_line("  " + body_line))
    resolved = payload.get("resolved")
    if isinstance(resolved, list):
        for entry in resolved:
            if isinstance(entry, dict):
                lines.extend(
                    _fold_line(
                        f"  resolved: {entry.get('entry_id')} "
                        f"from={entry.get('from_state')} op={entry.get('op')}"
                    )
                )
    rows = payload.get("files")
    if isinstance(rows, list) and rows and all(
        isinstance(row, dict) and "match" in row for row in rows
    ):
        lines.append(f"  files: {len(rows)}")
        for row in rows:
            lines.extend(
                _fold_line(
                    f"    - {row.get('relpath')} match={row.get('match')} "
                    f"live={row.get('live_sha256')} pre={row.get('pre_sha')} "
                    f"post={row.get('intended_post_sha')}"
                )
            )
    warnings = payload.get("warnings")
    if isinstance(warnings, list):
        for warning in warnings:
            if isinstance(warning, dict):
                lines.extend(
                    _fold_line(
                        f"  ! {warning.get('code', 'WARNING')}: "
                        f"{warning.get('message', '')}"
                    )
                )
    for key in (
        "targets",
        "categories",
        "rewritten_docs",
        "rewritten_books",
        "rewritten_captures",
        "moved_captures",
        "moved_assets",
        "consumed_captures",
        "captures",
        "exclusive_assets",
        "left_assets",
        "impacted_books",
        "pruned_books",
        "degenerate_books",
        "inbound_docs",
        "dangling_links",
        "orphan_captures",
        "oversized_docs",
        "invalid_files",
        "legacy_heading_markers",
        "unbooked_clusters",
        "interrupted_ops",
        "sync_conflicts",
        "migrated_docs",
        "relocations",
        "ambiguous_captures",
        "unmatched_captures",
    ):
        value = payload.get(key)
        if isinstance(value, list):
            lines.append(f"  {key}: {len(value)}")
            for item in value[:20]:
                lines.extend(
                    _fold_line(
                        "    - " + json.dumps(item, ensure_ascii=False, sort_keys=True)
                    )
                )
    normalizations = payload.get("slug_normalizations")
    if isinstance(normalizations, list) and normalizations:
        lines.append(f"  slug_normalizations: {len(normalizations)}")
        for item in normalizations[:20]:
            if isinstance(item, dict):
                lines.extend(_fold_line(
                    f"    - {item.get('original', '')} -> "
                    f"{item.get('normalized', '')} "
                    f"(persisted={item.get('legacy_slug_persisted')}, "
                    f"reason={item.get('reason', '')})"
                ))
    domain_map = payload.get("domain_mapping")
    if isinstance(domain_map, list) and domain_map:
        lines.append(f"  domain_mapping: {len(domain_map)}")
        for item in domain_map[:20]:
            if isinstance(item, dict):
                lines.extend(_fold_line(
                    f"    - {item.get('slug', '')}: {item.get('from', '')} -> "
                    f"{item.get('to', '')}"
                ))
    skipped = payload.get("skipped_metadata")
    if isinstance(skipped, dict):
        lines.append("  skipped_metadata:")
        for key in sorted(skipped):
            entry = skipped[key]
            count = entry.get("count") if isinstance(entry, dict) else entry
            lines.append(f"    - {key}: {count}")
    oracle = payload.get("oracle")
    if isinstance(oracle, dict):
        lines.append(
            f"  oracle: passed={oracle.get('passed')} "
            f"docs={oracle.get('docs_checked')} units={oracle.get('units_checked')}"
        )
    return "\n".join(lines)


def _pointer_target_path(path_dir: Path, home_path: Path) -> Path:
    """`--path <dir>` 的指针落点：$HOME 用全局指针路径，其余用局部指针路径。"""
    if path_dir == home_path:
        return home_path / KD_GLOBAL_POINTER_RELPATH
    return path_dir / KD_POINTER_RELPATH


def cmd_init(args):
    """`knowledgedock init [--scope global|local] [--path <dir>] [--store-dir <dir>]`。

    - 无任何 flag：探测现有 store（解析优先级照常）；未命中或命中对象
      缺合法 store.json 标记（如 $KNOWLEDGEDOCK_DIR 指向缺失目录 / 悬空指针）
      → exit 3 并提示（只在探测分支校验，不改 D5 解析优先级）。
    - `--scope local`：初始化 `<cwd>/.knowledgedock/`；
      `--scope global`：初始化 `~/.knowledgedock/`（幂等，已初始化不重写）。
    - `--store-dir <dir>`：显式 store 根目录（探测与初始化均优先于此，覆盖
      scope 默认落点）。
    - `--path <dir>`：额外在 `<dir>` 写 .agents 指针（`<dir>` 为 $HOME 时写
      `~/.agents/knowledgedock/config.json`，否则写 `<dir>/.agents/knowledgedock.json`）。
    """
    scope = getattr(args, "scope", None)
    path = getattr(args, "path", None)
    explicit = getattr(args, "store_dir", None)
    if scope is None and path is None:
        store = resolve_store(explicit_dir=explicit)
        if store is None or not store.is_initialized():
            payload = {
                "schema_version": KD_SCHEMA_VERSION,
                "status": "UNINITIALIZED_STORE",
                "hint": "运行 knowledgedock init --scope global 或 --scope local 初始化 store",
                "default_global": "~/.knowledgedock",
                "workspace_local": str(Path.cwd() / KD_STORE_DIRNAME),
            }
            return payload, KD_EXIT_UNINITIALIZED_STORE
        payload = {
            "schema_version": KD_SCHEMA_VERSION,
            "status": "OK",
            "store_root": str(store.root),
            "source": store.source,
        }
        return payload, KD_EXIT_OK
    if scope is None:
        raise KdInvalidInputError("--path 需要 --scope global|local 明确初始化范围")
    if explicit:
        root = Path(explicit).expanduser().resolve()
    elif scope == "global":
        root = Path.home() / KD_STORE_DIRNAME
    else:
        root = Path.cwd() / KD_STORE_DIRNAME
    store, created = initialize_store(root)
    pointer_path = None
    if path:
        path_dir = Path(path).expanduser().resolve()
        home_path = Path.home().resolve()
        pointer_path = _pointer_target_path(path_dir, home_path)
        pointer_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            pointer_path,
            json.dumps(
                {"store_dir": str(store.root)}, ensure_ascii=False, sort_keys=True
            )
            + "\n",
        )
    payload = {
        "schema_version": KD_SCHEMA_VERSION,
        "status": "OK",
        "store_root": str(store.root),
        "created": created,
        "already_initialized": not created,
        "pointer": str(pointer_path) if pointer_path is not None else None,
    }
    return payload, KD_EXIT_OK


def _add_store_dir_flag(parser: argparse.ArgumentParser, suppress_default: bool) -> None:
    """全局 `--store-dir <dir>`：顶层与每个子命令均接受（两种位置等效）。"""
    parser.add_argument(
        "--store-dir",
        dest="store_dir",
        default=argparse.SUPPRESS if suppress_default else None,
        help="显式 store 根目录（覆盖 $KNOWLEDGEDOCK_DIR 与向上解析）",
    )


def _add_json_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="JSON 输出模式")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="knowledgedock",
        description="KnowledgeDock CLI",
    )
    _add_store_dir_flag(parser, suppress_default=False)
    subparsers = parser.add_subparsers(dest="command", required=True)

    init_parser = subparsers.add_parser(
        "init",
        help="初始化 store（--scope 指定范围；无 flag 时探测现有 store）",
    )
    init_parser.add_argument(
        "--scope",
        choices=("global", "local"),
        default=None,
        help="global → ~/.knowledgedock；local → <cwd>/.knowledgedock",
    )
    init_parser.add_argument(
        "--path",
        default=None,
        help="额外在 <dir> 写 .agents 指针（需与 --scope 同用）",
    )
    _add_store_dir_flag(init_parser, suppress_default=True)
    _add_json_flag(init_parser)
    init_parser.set_defaults(handler=cmd_init)

    index_parser = subparsers.add_parser(
        "index",
        help="同步派生 SQLite FTS5 索引（--rebuild 强制冷重建并清 .dirty）",
    )
    index_parser.add_argument(
        "--rebuild",
        action="store_true",
        help="丢弃并冷重建全部派生表与 FTS5 索引",
    )
    _add_store_dir_flag(index_parser, suppress_default=True)
    _add_json_flag(index_parser)
    index_parser.set_defaults(handler=cmd_index)

    search_parser = subparsers.add_parser(
        "search",
        help="FTS5 检索（Top≤5 reference_only 卡片；1 字/多字 CJK 与混合词）",
    )
    search_parser.add_argument(
        "keywords", nargs="+", metavar="kw", help="检索关键词（可多个）"
    )
    search_parser.add_argument(
        "--category", default=None, help="按 category 过滤（category 语法）"
    )
    search_parser.add_argument(
        "--tier",
        choices=("all", "partial", "any"),
        default="all",
        help="累计最低命中层过滤（默认 all）",
    )
    _add_store_dir_flag(search_parser, suppress_default=True)
    _add_json_flag(search_parser)
    search_parser.set_defaults(handler=cmd_search)

    shelf_parser = subparsers.add_parser(
        "shelf",
        help="列出 shelf 文档（--category / --status 过滤；无 DB 冷扫描兜底）",
    )
    shelf_parser.add_argument(
        "--category", default=None, help="按 category 过滤（category 语法）"
    )
    shelf_parser.add_argument(
        "--status",
        choices=(KD_STATUS_RAW, KD_STATUS_CURATED),
        default=None,
        help="按有效状态 raw|curated 过滤",
    )
    _add_store_dir_flag(shelf_parser, suppress_default=True)
    _add_json_flag(shelf_parser)
    shelf_parser.set_defaults(handler=cmd_shelf)

    category_parser = subparsers.add_parser(
        "category",
        help="分类中文标签：list 只读 / set <category> <label> / remove <category>（categories.json）",
    )
    category_parser.add_argument(
        "category_action",
        choices=("list", "set", "remove"),
        help="category 动作",
    )
    category_parser.add_argument(
        "category", nargs="?", default=None, help="分类 slug（set/remove 必填）"
    )
    category_parser.add_argument(
        "label", nargs="?", default=None, help="中文标签（仅 set 必填）"
    )
    category_parser.add_argument(
        "--no-undo", action="store_true", help="不写 undo 条目"
    )
    category_parser.add_argument(
        "--ignore-interrupted", action="store_true", help="忽略未解决 pending 门控"
    )
    _add_store_dir_flag(category_parser, suppress_default=True)
    _add_json_flag(category_parser)
    category_parser.set_defaults(handler=cmd_category)

    read_parser = subparsers.add_parser(
        "read",
        help="读取 docs/<slug>.md（Markdown SSOT）或 index 列表",
    )
    read_parser.add_argument("slug", help="文档 slug，或特殊值 index")
    read_parser.add_argument(
        "--section", default=None, help="只返回指定标题小节"
    )
    read_parser.add_argument(
        "--with-captures",
        action="store_true",
        help="附带当前 pending captures 完整内容",
    )
    _add_store_dir_flag(read_parser, suppress_default=True)
    _add_json_flag(read_parser)
    read_parser.set_defaults(handler=cmd_read)

    capture_parser = subparsers.add_parser(
        "capture",
        help="追加 append-only 捕获（0 undo 槽）或 --delete 删除捕获",
    )
    capture_parser.add_argument(
        "slug", nargs="?", default=None, help="目标文档 slug"
    )
    capture_parser.add_argument(
        "--from-file", dest="from_file", default=None, help="捕获 Markdown 输入文件"
    )
    capture_parser.add_argument(
        "--title", default=None, help="新建 raw stub 时的标题（默认 slug）"
    )
    capture_parser.add_argument(
        "--category", default=None, help="新建 raw stub 时的 category（默认 general）"
    )
    capture_parser.add_argument(
        "--delete",
        dest="delete",
        default=None,
        metavar="CAPTURE_ID",
        help="删除指定 capture_id（<YYYYMMDD-HHMMSS>-<rand4>）",
    )
    capture_parser.add_argument(
        "--no-undo", action="store_true", help="capture --delete 不写 undo 条目"
    )
    capture_parser.add_argument(
        "--ignore-interrupted", action="store_true", help="忽略未解决 pending 门控"
    )
    _add_store_dir_flag(capture_parser, suppress_default=True)
    _add_json_flag(capture_parser)
    capture_parser.set_defaults(handler=cmd_capture)

    write_parser = subparsers.add_parser(
        "write",
        help="受保护文档写入（--base-sha 或 --create；SHRINK_GUARD + warnings[]）",
    )
    write_parser.add_argument("slug", help="文档 slug")
    write_parser.add_argument(
        "--from-file", dest="from_file", default=None, help="草稿 Markdown 输入文件"
    )
    write_parser.add_argument(
        "--base-sha", dest="base_sha", default=None, help="现有文档的 base SHA-256（必填）"
    )
    write_parser.add_argument(
        "--create", action="store_true", help="新建文档（目标必须不存在）"
    )
    write_parser.add_argument(
        "--consume",
        default=None,
        metavar="ALL|FILES",
        help="消费 captures：all 或逗号分隔的 capture_id",
    )
    write_parser.add_argument(
        "--allow-shrink", action="store_true", help="显式允许正文长度下降 >30%"
    )
    write_parser.add_argument(
        "--no-undo", action="store_true", help="不写 undo 条目"
    )
    write_parser.add_argument(
        "--ignore-interrupted", action="store_true", help="忽略未解决 pending 门控"
    )
    _add_store_dir_flag(write_parser, suppress_default=True)
    _add_json_flag(write_parser)
    write_parser.set_defaults(handler=cmd_write)

    book_parser = subparsers.add_parser(
        "book",
        help="书籍 create（O_EXCL）或 update|add|reorder|remove|delete（门控）",
    )
    book_parser.add_argument(
        "book_action",
        choices=("create", "update", "add", "reorder", "remove", "delete"),
        help="book 动作",
    )
    book_parser.add_argument("book_id", help="书籍 id（slug 语法）")
    book_parser.add_argument(
        "--from-file", dest="from_file", default=None, help="书籍 Markdown 输入文件"
    )
    book_parser.add_argument(
        "--base-sha", dest="base_sha", default=None, help="单文件编辑的 base SHA-256"
    )
    book_parser.add_argument(
        "--plan-token",
        dest="plan_token",
        default=None,
        help="--dry-run 返回的 plan_token（需 --yes）",
    )
    book_parser.add_argument(
        "--dry-run", action="store_true", help="只输出 plan_token，不写盘"
    )
    book_parser.add_argument(
        "--yes", action="store_true", help="确认应用 plan_token"
    )
    book_parser.add_argument(
        "--no-undo", action="store_true", help="不写 undo 条目"
    )
    book_parser.add_argument(
        "--ignore-interrupted", action="store_true", help="忽略未解决 pending 门控"
    )
    _add_store_dir_flag(book_parser, suppress_default=True)
    _add_json_flag(book_parser)
    book_parser.set_defaults(handler=cmd_book)

    rename_parser = subparsers.add_parser(
        "rename",
        help="改名文档（迁移 captures/assets、围栏感知链接重写、legacy_slugs）",
    )
    rename_parser.add_argument("old_slug", help="当前 slug")
    rename_parser.add_argument("new_slug", help="目标 slug")
    rename_parser.add_argument(
        "--dry-run", action="store_true", help="只输出 plan_token，不写盘"
    )
    rename_parser.add_argument(
        "--yes", action="store_true", help="确认应用 plan_token"
    )
    rename_parser.add_argument(
        "--plan-token", dest="plan_token", default=None, help="--dry-run 返回的 plan_token"
    )
    rename_parser.add_argument(
        "--no-undo", action="store_true", help="不写 undo 条目"
    )
    rename_parser.add_argument(
        "--ignore-interrupted", action="store_true", help="忽略未解决 pending 门控"
    )
    _add_store_dir_flag(rename_parser, suppress_default=True)
    _add_json_flag(rename_parser)
    rename_parser.set_defaults(handler=cmd_rename)

    merge_parser = subparsers.add_parser(
        "merge",
        help="合并 src 入 dst（PENDING_CAPTURES 守卫；--move-captures | --consume）",
    )
    merge_parser.add_argument("src_slug", help="源 slug（合并后删除）")
    merge_parser.add_argument("dst_slug", help="目标 slug")
    merge_parser.add_argument(
        "--from-file", dest="from_file", default=None, help="dst 新内容 Markdown 输入文件"
    )
    merge_parser.add_argument(
        "--move-captures", action="store_true", help="迁移 src captures 到 dst（更新 target_slug/target_k_uid）"
    )
    merge_parser.add_argument(
        "--consume", action="store_true", help="合并时移除 src captures"
    )
    merge_parser.add_argument(
        "--dry-run", action="store_true", help="只输出 plan_token，不写盘"
    )
    merge_parser.add_argument(
        "--yes", action="store_true", help="确认应用 plan_token"
    )
    merge_parser.add_argument(
        "--plan-token", dest="plan_token", default=None, help="--dry-run 返回的 plan_token"
    )
    merge_parser.add_argument(
        "--no-undo", action="store_true", help="不写 undo 条目"
    )
    merge_parser.add_argument(
        "--ignore-interrupted", action="store_true", help="忽略未解决 pending 门控"
    )
    _add_store_dir_flag(merge_parser, suppress_default=True)
    _add_json_flag(merge_parser)
    merge_parser.set_defaults(handler=cmd_merge)

    delete_parser = subparsers.add_parser(
        "delete",
        help="删除文档（--dry-run 影响面 + plan_token；--yes --plan-token 执行）",
    )
    delete_parser.add_argument("target", help="文档 slug（保留名 index 不可删除）")
    delete_parser.add_argument(
        "--dry-run", action="store_true", help="只输出影响面与 plan_token，不写盘"
    )
    delete_parser.add_argument(
        "--yes", action="store_true", help="确认应用 plan_token"
    )
    delete_parser.add_argument(
        "--plan-token", dest="plan_token", default=None, help="--dry-run 返回的 plan_token"
    )
    delete_parser.add_argument(
        "--no-undo", action="store_true", help="不写 undo 条目"
    )
    delete_parser.add_argument(
        "--ignore-interrupted", action="store_true", help="忽略未解决 pending 门控"
    )
    _add_store_dir_flag(delete_parser, suppress_default=True)
    _add_json_flag(delete_parser)
    delete_parser.set_defaults(handler=cmd_delete)

    undo_parser = subparsers.add_parser(
        "undo",
        help="撤销 pending（优先）/ committed 条目；--discard-pending [--yes] 非破坏放弃",
    )
    undo_parser.add_argument(
        "--force", action="store_true", help="忽略第三哈希 STALE_BASE 强制还原"
    )
    undo_parser.add_argument(
        "--discard-pending",
        action="store_true",
        help="打印受影响文件 live 状态并放弃最旧 pending 条目（需 --yes）",
    )
    undo_parser.add_argument(
        "--yes", action="store_true", help="显式同意 --discard-pending"
    )
    _add_store_dir_flag(undo_parser, suppress_default=True)
    _add_json_flag(undo_parser)
    undo_parser.set_defaults(handler=cmd_undo)

    doctor_parser = subparsers.add_parser(
        "doctor",
        help="只读诊断（dangling_links / orphan_captures / degenerate_books / ...）",
    )
    doctor_parser.add_argument(
        "--fix-rebind",
        dest="fix_rebind",
        action="store_true",
        help="按 target_k_uid 唯一匹配重绑孤儿 capture（受保护多文件变更）",
    )
    doctor_parser.add_argument(
        "--dry-run", action="store_true", help="--fix-rebind 只输出 plan_token，不写盘"
    )
    doctor_parser.add_argument(
        "--yes", action="store_true", help="确认应用 --fix-rebind plan_token"
    )
    doctor_parser.add_argument(
        "--plan-token",
        dest="plan_token",
        default=None,
        help="--fix-rebind --dry-run 返回的 plan_token",
    )
    doctor_parser.add_argument(
        "--no-undo", action="store_true", help="不写 undo 条目"
    )
    doctor_parser.add_argument(
        "--ignore-interrupted", action="store_true", help="忽略未解决 pending 门控"
    )
    _add_store_dir_flag(doctor_parser, suppress_default=True)
    _add_json_flag(doctor_parser)
    doctor_parser.set_defaults(handler=cmd_doctor)

    open_parser = subparsers.add_parser(
        "open",
        help="增量刷新索引/站点后在默认浏览器打开首页或 docs/<slug>.html",
    )
    open_parser.add_argument(
        "slug", nargs="?", default=None, help="文档 slug（省略则打开站点首页）"
    )
    _add_store_dir_flag(open_parser, suppress_default=True)
    _add_json_flag(open_parser)
    open_parser.set_defaults(handler=cmd_open)

    serve_parser = subparsers.add_parser(
        "serve",
        help="本地实时服务器（默认 127.0.0.1；--lan 显式局域网；Host 白名单 + 0 CORS）",
    )
    serve_parser.add_argument(
        "--port",
        type=_kd_parse_port,
        default=KD_SERVE_DEFAULT_PORT,
        help=f"监听端口（默认 {KD_SERVE_DEFAULT_PORT}；0 = 临时端口）",
    )
    serve_parser.add_argument(
        "--lan",
        action="store_true",
        help="显式绑定 0.0.0.0（局域网可访问，打印横幅；默认仅回环）",
    )
    _add_store_dir_flag(serve_parser, suppress_default=True)
    _add_json_flag(serve_parser)
    serve_parser.set_defaults(handler=cmd_serve)

    export_parser = subparsers.add_parser(
        "export",
        help="导出：--book 单文件 HTML / --site 可移植站点目录 / --zip SSOT 备份（仅导出）",
    )
    export_group = export_parser.add_mutually_exclusive_group(required=True)
    export_group.add_argument(
        "--book",
        dest="book",
        default=None,
        metavar="BOOK_ID",
        help="导出自包含单文件 HTML 书籍（data-URI 图片，脚本惰性）",
    )
    export_group.add_argument(
        "--site",
        dest="site",
        action="store_true",
        help="复制 .kd/site/ 树到 --out 目录（可移植文件夹）",
    )
    export_group.add_argument(
        "--zip",
        dest="zip",
        action="store_true",
        help="导出 SSOT zip 备份（docs/books/captures/assets + categories.json + manifest-sha256.txt）",
    )
    export_parser.add_argument(
        "--out",
        dest="out",
        required=True,
        help="输出路径（--book/--zip 为文件；--site 为目录）",
    )
    export_parser.add_argument(
        "--include-pending",
        dest="include_pending",
        action="store_true",
        help=(
            "仅与 --site 组合：保留待整理素材折叠预览与对应媒体"
            "（默认剥离预览与 capture 独占媒体）"
        ),
    )
    _add_store_dir_flag(export_parser, suppress_default=True)
    _add_json_flag(export_parser)
    export_parser.set_defaults(handler=cmd_export)

    migrate_parser = subparsers.add_parser(
        "migrate-topicdock",
        help="从旧版 ~/.topicdock/knowledge/ 一次性只读迁移（覆盖核对 + 确定性书籍）",
    )
    migrate_parser.add_argument(
        "--from",
        dest="from_dir",
        required=True,
        help="旧版 legacy knowledge 目录（只读；0 写入）",
    )
    migrate_parser.add_argument(
        "--mark-raw",
        dest="mark_raw",
        action="append",
        default=None,
        metavar="SLUGS",
        help="逗号分隔的 slug 列表：迁移为 raw 状态（默认 curated）",
    )
    migrate_parser.add_argument(
        "--books-from-extends",
        dest="books_from_extends",
        action="store_true",
        help="按顶层 Hub（0 出 extends 且 >=1 入 extends）派生确定性书籍",
    )
    migrate_parser.add_argument(
        "--book",
        dest="book",
        action="append",
        default=None,
        metavar="ID:TITLE:SLUGS",
        help="显式创建书籍（可重复；与 --books-from-extends 互斥）",
    )
    migrate_parser.add_argument(
        "--ignore-pending",
        dest="ignore_pending",
        action="store_true",
        help="忽略旧版父 store 中存活的知识相关 pending 日志",
    )
    _add_store_dir_flag(migrate_parser, suppress_default=True)
    _add_json_flag(migrate_parser)
    migrate_parser.set_defaults(handler=cmd_migrate_topicdock)
    return parser


def main(argv=None) -> int:
    """knowledgedock CLI 入口；返回进程退出码（argparse 用法错误自身以 2 退出）。"""
    parser = _build_parser()
    args = parser.parse_args(argv)
    as_json = bool(getattr(args, "json", False))
    try:
        result, code = args.handler(args)
    except Exception as exc:  # 兜底：异常按退出码契约映射，绝不裸 traceback
        code, status = kd_exit_code(exc)
        result = {
            "schema_version": KD_SCHEMA_VERSION,
            "status": status,
            "error": f"{type(exc).__name__}: {exc}",
        }
    if result is None:  # 自有流式输出的阻塞命令（knowledgedock serve）：已自行输出，不二次打印
        return code
    sys.stdout.write(_format_output(result, as_json) + "\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
