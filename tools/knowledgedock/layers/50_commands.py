# ===================== knowledgedock L5: 命令核心（capture / write / book / rename / merge / delete / undo / doctor） =====================
# 命令层把 M5 的守卫/undo 库层接到 CLI：全部受保护变更经 kd_apply_mutation
# （锁内守卫优先 → pending → mutate → committed → evict）；`capture <slug>`
# 为 append-only（0 undo 槽、不受 INTERRUPTED_OP 门控，H1 仅告警）；
# `doctor` 只读、不受门控。多文件变更（rename / merge / delete）以
# `--dry-run` 发出 per-file `{relpath: sha256}` plan_token（base64url JSON），
# 应用时在锁内逐文件核对 live SHA。

KD_DOCTOR_OVERSIZED_DOC_CHARS = 12000  # oversized_docs 阈值（正文字符数）
KD_TEXT_WALL_CHARS = 400  # >400 字符未断行文本墙告警阈值
KD_DEFAULT_CATEGORY = "general"  # capture 新建 raw stub 的默认 category

KD_WARN_PENDING_OVERLAP = "PENDING_OVERLAP"
KD_WARN_MISSING_CALLOUT = "MISSING_CALLOUT"
KD_WARN_TEXT_WALL = "TEXT_WALL"
KD_WARN_DANGLING_LINKS = "DANGLING_LINKS"
KD_WARN_EMPTY_RAW_STUB = "EMPTY_RAW_STUB"
KD_WARN_LEGACY_HEADING_MARKERS = "LEGACY_HEADING_MARKERS"

KD_UNDO_RESOLUTION_PATHS = ("knowledgedock undo", "knowledgedock undo --discard-pending --yes")

# C4：旧版迁移残留在标题尾部的锚点标记（doctor 只读建议与 write 告警共用；
# 仅扫非代码块 ATX 标题，经 `_kd_iter_body_lines` 围栏感知分类）。
_KD_LEGACY_HEADING_MARKER_RE = re.compile(
    r"\s+\[(?:sec_id=[A-Za-z0-9_]+(?:\s+·\s+role=[A-Za-z0-9_-]+)?"
    r"|role=[A-Za-z0-9_-]+)\]\s*$"
)


# ---- 时间 / 标识 / 输入文件辅助 ----


def _kd_today() -> str:
    return time.strftime("%Y-%m-%d")


def _kd_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _kd_new_k_uid() -> str:
    return "k-" + uuid.uuid4().hex


def _kd_read_input_text(path, label: str) -> str:
    """读取 `--from-file` 输入文件为 UTF-8 文本；缺失/不可读/非 UTF-8 → INVALID_INPUT。"""
    if not isinstance(path, str) or not path.strip():
        raise KdUsageError(f"缺少 {label} 输入文件路径")
    try:
        raw = Path(path).expanduser().read_bytes()
    except OSError as exc:
        raise KdInvalidInputError(f"无法读取 {label} 文件: {path} ({exc})")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise KdInvalidInputError(f"{label} 文件不是合法 UTF-8: {path} ({exc})")


def _kd_create_file_exclusive(path: Path, content) -> bool:
    """O_CREAT|O_EXCL 独占创建文件（str 按 UTF-8 落盘，bytes 原样）；已存在返回 False。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        return False
    try:
        data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            path.unlink()
        except OSError:
            pass
        raise
    return True


def _kd_rmdir_if_empty(path: Path) -> bool:
    try:
        path.rmdir()
        return True
    except OSError:
        return False


def _kd_prune_empty_dirs(root: Path) -> None:
    """自底向上移除 root 下已空的目录（含 root 本身）；非空目录保留。"""
    root = Path(root)
    if not root.is_dir():
        return
    for path in sorted(root.rglob("*"), key=lambda item: len(item.parts), reverse=True):
        if path.is_dir():
            _kd_rmdir_if_empty(path)
    _kd_rmdir_if_empty(root)


def _kd_mutation_flags(args) -> dict:
    return {
        "no_undo": bool(getattr(args, "no_undo", False)),
        "ignore_interrupted": bool(getattr(args, "ignore_interrupted", False)),
    }


def _kd_merge_raw_blocks(existing_blocks, draft_blocks) -> list:
    """保留现有文档的未知 frontmatter 原始块（draft 未声明的同名键不丢失）。"""
    draft_keys = set()
    for block in draft_blocks:
        match = _KEY_LINE_RE.match(block.split("\n", 1)[0])
        if match is not None:
            draft_keys.add(match.group(1))
    merged = list(draft_blocks)
    for block in existing_blocks:
        match = _KEY_LINE_RE.match(block.split("\n", 1)[0])
        if match is not None and match.group(1) in draft_keys:
            continue
        merged.append(block)
    return merged


# ---- 围栏 / 行内代码感知的链接扫描与重写（复用 M3 围栏判定） ----


def _kd_fence_blocks(lines) -> list:
    """CommonMark 子集围栏块 `[(open_idx, close_idx, info, closed)]`；未闭合开启
    行在 CommonMark 中延续到文末（EOF）——按代码块保护到末行（closed=False，
    close_idx = 末行索引，该行是代码内容而非关闭围栏）。"""
    blocks = []
    i = 0
    n = len(lines)
    while i < n:
        opener = _capture_fence_open(lines[i])
        if opener is None:
            i += 1
            continue
        ch, run = opener
        info = lines[i].lstrip(" ")[run:].strip()
        close_idx = None
        for j in range(i + 1, n):
            if _capture_fence_closer_run(lines[j], ch) >= run:
                close_idx = j
                break
        if close_idx is None:
            blocks.append((i, n - 1, info, False))
            break
        blocks.append((i, close_idx, info, True))
        i = close_idx + 1
    return blocks


def _kd_is_mermaid_flowchart_block(info: str, content_lines) -> bool:
    """围栏 info 以 mermaid 开头且首条非空非注释指令为 flowchart/graph。"""
    if not info.lower().startswith("mermaid"):
        return False
    for line in content_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("%%"):
            continue
        return stripped.lower().startswith(("flowchart", "graph"))
    return False


def _kd_iter_body_lines(text: str) -> list:
    """逐行分类：`[(line, kind, mermaid)]`；kind ∈ prose / fence_delim / code /
    mermaid_flowchart（Mermaid flowchart 围栏内容行）。未闭合围栏到 EOF 全为
    代码内容（开启行是 fence_delim）。"""
    lines = text.split("\n")
    block_of = {}
    for open_idx, close_idx, info, closed in _kd_fence_blocks(lines):
        content = lines[open_idx + 1:close_idx + 1] if closed else lines[open_idx + 1:]
        mermaid = _kd_is_mermaid_flowchart_block(info, content)
        for idx in range(open_idx, close_idx + 1):
            block_of[idx] = (open_idx, close_idx if closed else None, mermaid)
    classified = []
    for idx, line in enumerate(lines):
        block = block_of.get(idx)
        if block is None:
            classified.append((line, "prose", False))
            continue
        open_idx, close_idx, mermaid = block
        if idx == open_idx or (close_idx is not None and idx == close_idx):
            classified.append((line, "fence_delim", False))
        elif mermaid:
            classified.append((line, "mermaid_flowchart", True))
        else:
            classified.append((line, "code", False))
    return classified


def _kd_split_inline_code(text: str) -> list:
    """按行内代码跨度切文本：`[(segment, is_code)]`；反引号 run 长度 N 开启、
    同长度 N 的后续 run 关闭（跨度可跨换行——调用方按段落传入，不按孤立行）；
    找不到关闭 run 时该 run 按普通文本处理。"""
    segments = []
    buf = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] != "`":
            buf.append(text[i])
            i += 1
            continue
        run = 1
        while i + run < n and text[i + run] == "`":
            run += 1
        j = i + run
        close = -1
        while j < n:
            if text[j] == "`":
                other = 1
                while j + other < n and text[j + other] == "`":
                    other += 1
                if other == run:
                    close = j
                    break
                j += other
                continue
            j += 1
        if close < 0:
            buf.append(text[i:i + run])
            i += run
            continue
        if buf:
            segments.append(("".join(buf), False))
            buf = []
        segments.append((text[i:close + run], True))
        i = close + run
    if buf:
        segments.append(("".join(buf), False))
    return segments


# CommonMark 块级结构（行内代码跨度不得跨段落合并进这些结构）
_KD_QUOTE_PREFIX_RE = re.compile(r"^ {0,3}> ?")
_KD_ATX_HEADING_LINE_RE = re.compile(r"^ {0,3}#{1,6}(?:[ \t]|$)")
_KD_LIST_ITEM_LINE_RE = re.compile(r"^( {0,3})([-+*]|\d{1,9}[.)])([ \t]*)(.*)$")
_KD_SETEXT_UNDERLINE_LINE_RE = re.compile(r"^ {0,3}(?:=+|-+)[ \t]*$")
_KD_THEMATIC_BREAK_LINE_RE = re.compile(
    r"^ {0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$"
)


def _kd_strip_quote_prefix(line: str):
    """剥掉行首全部块引用标记（`>` / `>>` / `> >`），返回 `(quote_depth, content)`。"""
    depth = 0
    while True:
        match = _KD_QUOTE_PREFIX_RE.match(line)
        if match is None:
            return depth, line
        depth += 1
        line = line[match.end():]


def _kd_list_item_info(content: str):
    """列表项首行解析：返回 `(content_col, ordered_start, empty)`；非列表项返回 None。
    `content_col` 为项内容起始列（后续缩进达到该列的行属于该项）。"""
    match = _KD_LIST_ITEM_LINE_RE.match(content)
    if match is None:
        return None
    indent, marker, spaces, rest = match.groups()
    if spaces == "" and rest != "":
        return None  # 标记后必须跟空白或行尾
    gap = len(spaces)
    empty = not rest.strip()
    if empty or gap > 4:
        gap = 1
    start = int(marker[:-1]) if marker[-1] in ".)" else None
    return len(indent) + len(marker) + gap, start, empty


def _kd_iter_body_units(text: str):
    """把正文切成按 CommonMark 块结构分组的单元（行内代码跨度只在单元内配对）：

    - `("blank", line)`：空行（含空引用行 `>`），段落终止；
    - `("paragraph", [lines])`：一个段落 / 单行块（ATX 标题、分隔线）/ setext 标题
      （含下划线行）；块引用（含嵌套 `>>`、引用内列表项）内属于同一段落的各物理行
      保持分组，惰性续行并入引用段落；进入/离开引用块或深度变化时终止分组；
    - `("mermaid_flowchart", line)` / `("other", line)`：Mermaid flowchart 围栏内容行
      / 其它非 prose 行（围栏分隔行与代码行）。

    列表标记能否打断活动段落遵循 CommonMark：打断时必须非空项且有序列表起始号为 1；
    无活动段落、或标记位于上一列表项内容列之前（同级/外层新项）时按普通列表项开启。
    """
    para = []
    state = {"depth": 0, "item_col": None}

    def flush():
        if para:
            unit = ("paragraph", list(para))
            para.clear()
            return [unit]
        return []

    for line, kind, _mermaid in _kd_iter_body_lines(text):
        if kind != "prose":
            yield from flush()
            yield (("mermaid_flowchart" if kind == "mermaid_flowchart" else "other"), line)
            continue
        depth, content = _kd_strip_quote_prefix(line)
        if not content.strip():
            yield from flush()
            yield ("blank", line)
            continue
        if para and depth > state["depth"]:
            yield from flush()  # 进入更深一层引用块
        active = bool(para)
        same_container = active and depth == state["depth"]
        restricted = same_container and (
            state["item_col"] is None
            or len(content) - len(content.lstrip(" ")) >= state["item_col"]
        )
        item = _kd_list_item_info(content)
        if (
            restricted
            and _KD_SETEXT_UNDERLINE_LINE_RE.match(content)
        ):
            para.append(line)
            yield from flush()
            continue
        if _KD_THEMATIC_BREAK_LINE_RE.match(content) or _KD_ATX_HEADING_LINE_RE.match(
            content
        ):
            yield from flush()
            yield ("paragraph", [line])
            continue
        if item is not None:
            content_col, start, empty = item
            interrupts = not restricted or (not empty and start in (None, 1))
            if interrupts:
                yield from flush()
                para.append(line)
                state["depth"], state["item_col"] = depth, content_col
                continue
        if not active:
            state["depth"], state["item_col"] = depth, None
        para.append(line)
    yield from flush()


def _kd_rewrite_links_in_text(text: str, old_slug: str, new_slug: str):
    """重写正文中的 `[[old]]` 与 `assets/old/`：围栏代码块（含未闭合到 EOF 的
    围栏）与行内代码（按段落解析，可跨行；在 CommonMark 块级中断处终止分组）
    保持不动，Mermaid flowchart 围栏内只更新 `[[old...]]` 节点链接。
    返回 (new_text, count)。"""
    link_re = re.compile(r"\[\[" + re.escape(old_slug) + r"(?=[\]|#])")
    old_asset = f"assets/{old_slug}/"
    new_asset = f"assets/{new_slug}/"

    def rewrite(chunk):
        rewritten, hits = link_re.subn("[[" + new_slug, chunk)
        asset_hits = rewritten.count(old_asset)
        if asset_hits:
            rewritten = rewritten.replace(old_asset, new_asset)
        return rewritten, hits + asset_hits

    out = []
    total = 0

    def process_paragraph(lines):
        nonlocal total
        if not lines:
            return []
        joined = "\n".join(lines)
        pieces = []
        for segment, is_code in _kd_split_inline_code(joined):
            if is_code:
                pieces.append(segment)
            else:
                rewritten, hits = rewrite(segment)
                total += hits
                pieces.append(rewritten)
        return "".join(pieces).split("\n")

    for unit_kind, payload in _kd_iter_body_units(text):
        if unit_kind == "paragraph":
            out.extend(process_paragraph(payload))
        elif unit_kind == "mermaid_flowchart":
            rewritten, hits = rewrite(payload)
            total += hits
            out.append(rewritten)
        else:
            out.append(payload)
    return "\n".join(out), total


_KD_WIKILINK_RE = re.compile(r"\[\[([^\[\]|#]+)(?:#[^\[\]|]*)?(?:\|[^\[\]]*)?\]\]")


def _kd_extract_wikilinks(text: str) -> list:
    """提取正文中可解析的 `[[slug]]` 目标（围栏代码块（含未闭合到 EOF）与行内
    代码（按段落解析，可跨行；块级中断处终止分组）之外；Mermaid flowchart
    围栏内的节点链接计入）。按出现顺序去重。"""
    found = []

    def scan(chunk):
        for match in _KD_WIKILINK_RE.finditer(chunk):
            target = match.group(1).strip()
            if KD_SLUG_RE.fullmatch(target) and target not in found:
                found.append(target)

    def scan_paragraph(lines):
        if not lines:
            return
        joined = "\n".join(lines)
        for segment, is_code in _kd_split_inline_code(joined):
            if not is_code:
                scan(segment)

    for unit_kind, payload in _kd_iter_body_units(text):
        if unit_kind == "paragraph":
            scan_paragraph(payload)
        elif unit_kind == "mermaid_flowchart":
            scan(payload)
    return found


def _kd_rewrite_doc_text(text: str, slug: str, old_slug: str, new_slug: str):
    """改写 docs 文本正文链接；无命中返回 (None, 0)。"""
    doc = parse_doc_text(text, slug=slug)
    body, count = _kd_rewrite_links_in_text(doc.body, old_slug, new_slug)
    if count == 0:
        return None, 0
    doc.body = body
    return render_doc_text(doc), count


def _kd_rewrite_book_text(text: str, book_id: str, old_slug: str, new_slug: str):
    """改写书籍目录条目目标与 intro/display/gloss 链接；无命中返回 (None, 0)。"""
    book = parse_book_text(text, book_id=book_id)
    intro, intro_hits = _kd_rewrite_links_in_text(book.intro, old_slug, new_slug)
    changed = intro_hits > 0
    new_parts = []
    for part_title, entries in book.parts:
        new_entries = []
        for entry in entries:
            display, display_hits = _kd_rewrite_links_in_text(
                entry.display, old_slug, new_slug
            )
            gloss, gloss_hits = _kd_rewrite_links_in_text(
                entry.gloss, old_slug, new_slug
            )
            target = entry.target_slug
            if target == old_slug:
                target = new_slug
                changed = True
            if display_hits or gloss_hits:
                changed = True
            new_entries.append(
                KdBookEntry(
                    target_slug=target,
                    heading=entry.heading,
                    display=display,
                    gloss=gloss,
                )
            )
        new_parts.append((part_title, new_entries))
    if not changed:
        return None, 0
    book.intro = intro
    book.parts = new_parts
    return render_book_text(book), 1


def _kd_rewrite_capture_text(
    text: str,
    capture_id: str,
    old_slug: str,
    new_slug: str,
    *,
    new_target_slug=None,
    new_k_uid=None,
):
    """改写 capture 正文链接（可选更新 target_slug / target_k_uid）；
    无法解析或 0 变更返回 (None, 0)。"""
    try:
        capture = parse_capture_text(text, capture_id=capture_id)
    except (KdYamlError, KdInvalidInputError):
        return None, 0
    core, hits1 = _kd_rewrite_links_in_text(capture.core, old_slug, new_slug)
    examples, hits2 = _kd_rewrite_links_in_text(capture.examples, old_slug, new_slug)
    confusion, hits3 = _kd_rewrite_links_in_text(capture.confusion, old_slug, new_slug)
    retargeted = new_target_slug is not None and capture.target_slug != new_target_slug
    reuid = new_k_uid is not None and capture.target_k_uid != new_k_uid
    if hits1 + hits2 + hits3 == 0 and not retargeted and not reuid:
        return None, 0
    capture.core = core
    capture.examples = examples
    capture.confusion = confusion
    if new_target_slug is not None:
        capture.target_slug = new_target_slug
    if new_k_uid is not None:
        capture.target_k_uid = new_k_uid
    return render_capture_text(capture), hits1 + hits2 + hits3 + int(retargeted) + int(reuid)


# ---- plan_token 编码与多文件变更计划辅助 ----


def _kd_encode_plan_token(token: dict) -> str:
    raw = json.dumps(token, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _kd_decode_plan_token(text) -> dict:
    if not isinstance(text, str) or not text.strip():
        raise KdInvalidInputError("plan_token 必须是非空字符串（先 --dry-run 获取）")
    stripped = text.strip()
    padded = stripped + "=" * (-len(stripped) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        token = json.loads(raw.decode("utf-8"))
    except (ValueError, TypeError, UnicodeDecodeError):
        raise KdInvalidInputError("plan_token 无法解析（需 --dry-run 返回的 token）")
    if not isinstance(token, dict) or not token:
        raise KdInvalidInputError("plan_token 内容非法：需非空 {relpath: sha256|null} 映射")
    for relpath, expected in token.items():
        _kd_validate_relpath(relpath)
        if expected is not None and (not isinstance(expected, str) or not expected.strip()):
            raise KdInvalidInputError(f"plan_token 值非法: {relpath}={expected!r}")
    return token


def _kd_plan_token_from_changes(changes) -> dict:
    token = {}
    for change in changes:
        token[change.relpath] = (
            None if change.kind == KD_FILE_KIND_CREATE else change.expected_sha
        )
    return token


def _kd_plan_token_from_plan(changes, extra_targets=None) -> dict:
    """完整计划 token：变更目标 ∪ 只读受影响目标（如 delete 的入链 docs /
    impacted books）。"""
    token = _kd_plan_token_from_changes(changes)
    if extra_targets:
        token.update(extra_targets)
    return token


def _kd_plan_payload(store: KdStore, summary: dict, token: dict) -> dict:
    payload = {
        "schema_version": KD_SCHEMA_VERSION,
        "status": "OK",
        "store_root": str(store.root),
        "dry_run": True,
        "plan_token": _kd_encode_plan_token(token),
        "targets": sorted(token),
    }
    payload.update(summary)
    return payload


def _kd_make_plan_prepare(plan_builder, state: dict):
    """构造锁内重算回调：`kd_apply_mutation` 取得排他锁后调用
    `plan_builder(store) -> (changes, summary, extra_targets)`，在**同一把锁内**
    重建完整计划并返回 `(changes, plan_targets)`；summary 存入 state 供回包使用。
    token 与 plan_targets 的集合/哈希核对由 SHA_PLAN 守卫在 INTERRUPTED_OP
    之后执行（锁内、写任何 pending 条目之前）。"""

    def prepare(store):
        changes, summary, extra_targets = plan_builder(store)
        targets = _kd_plan_token_from_plan(changes, extra_targets)
        state["summary"] = summary
        return changes, targets

    return prepare


# ---- 守卫（op 作用域注册：SHRINK_GUARD / PENDING_CAPTURES） ----


def _kd_apply_with_guards(
    store: KdStore,
    op: str,
    changes=None,
    *,
    guards=(),
    plan_token=None,
    flags=None,
    prepare=None,
) -> dict:
    """临时注册 op 专属守卫后执行受保护变更（守卫序仍取自 KD_GUARD_ORDER），
    结束即恢复注册表。`prepare` 在锁内重建计划（见 `_kd_make_plan_prepare`）。"""
    for name, guard_fn in guards:
        kd_register_guard(name, guard_fn)
    try:
        return kd_apply_mutation(
            store, op, changes, plan_token=plan_token, flags=flags, prepare=prepare
        )
    finally:
        for name, _guard_fn in guards:
            kd_unregister_guard(name)


def _kd_guard_shrink_for(slug: str, allow_shrink: bool):
    """SHRINK_GUARD：现有有效 curated 文档正文长度下降 >30% 且未显式
    --allow-shrink 时拒绝（锁内只读判定，0 磁盘写入）。"""

    def guard(ctx: KdGuardContext) -> None:
        if allow_shrink or ctx.op != "write":
            return
        relpath = f"docs/{slug}.md"
        change = next((c for c in ctx.changes if c.relpath == relpath), None)
        if change is None or change.kind != KD_FILE_KIND_REPLACE:
            return
        snapshot = (ctx.extras or {}).get("snapshot") or {}
        record = snapshot.get(relpath) or {}
        raw = record.get("raw")
        if not raw:
            return
        try:
            existing = parse_doc_text(raw.decode("utf-8"), slug=slug)
        except (KdYamlError, KdInvalidInputError, UnicodeDecodeError):
            return
        pending = count_pending_captures(ctx.store, slug)
        if derive_effective_status(existing.status, pending) != KD_STATUS_CURATED:
            return
        try:
            new_doc = parse_doc_text(change.post_text, slug=slug)
        except (KdYamlError, KdInvalidInputError):
            return
        old_len = len(existing.body)
        new_len = len(new_doc.body)
        if old_len > 0 and (old_len - new_len) * 10 > old_len * 3:
            drop_pct = int(round((old_len - new_len) * 100.0 / old_len))
            raise KdGuardError(
                KD_GUARD_SHRINK,
                f"正文长度由 {old_len} 降至 {new_len}（下降 {drop_pct}% > 30%）；"
                "确认删减请显式 --allow-shrink",
            )

    return guard


def _kd_guard_pending_captures_for(src_slug: str):
    """PENDING_CAPTURES：merge 未带 --move-captures / --consume 且 src 仍有
    未消费 captures 时拒绝（锁内只读判定，0 磁盘写入）。"""

    def guard(ctx: KdGuardContext) -> None:
        count = count_pending_captures(ctx.store, src_slug)
        if count > 0:
            raise KdGuardError(
                KD_GUARD_PENDING_CAPTURES,
                f"src {src_slug} 仍有 {count} 条未消费 captures；"
                "请先 knowledgedock write --consume，或显式 --move-captures / --consume",
            )

    return guard


def _kd_raise_if_pending_captures(store: KdStore, src_slug: str, move_captures: bool, consume: bool) -> None:
    """dry-run 侧的前置同义判定（dry-run 不写盘，无需锁内守卫）。"""
    if move_captures or consume:
        return
    count = count_pending_captures(store, src_slug)
    if count > 0:
        raise KdGuardError(
            KD_GUARD_PENDING_CAPTURES,
            f"src {src_slug} 仍有 {count} 条未消费 captures；"
            "请先 knowledgedock write --consume，或显式 --move-captures / --consume",
        )


# ---- 提交后派生同步（fail-soft） ----


def _kd_post_commit_sync(store: KdStore):
    """提交后增量同步派生 SQLite + 刷新 E2 站点脏集（fail-soft）：失败返回
    derived_sync_warning 文本并落 `.kd/.dirty`；成功返回 None。"""
    try:
        with FileLock(store.lock_path):
            _kd_sync_locked(store, rebuild=False)
            _kd_refresh_site_locked(store, rebuild=False)
    except Exception as exc:  # noqa: BLE001 — 派生刷新失败一律 fail-soft
        _kd_mark_dirty(store)
        return f"derived_sync_warning: {type(exc).__name__}: {exc}"
    return None


# ---- write 结构化 warnings[] ----


_KD_CALLOUT_RE = re.compile(r"^\s*>\s*\[!卡点\]")


def _kd_doc_link_universe(store: KdStore, extra_slugs=(), prefer_index=False):
    """可解析链接目标集合：现存 doc slug ∪ 全部 legacy_slugs（另加 extra_slugs）。

    `prefer_index=True`（write 警告等已同步派生索引的热路径）优先读派生 DB 的
    docs 行，避免 3,000 文档规模下全量重新解析每个 Markdown 文件；DB 不可用
    时回退冷扫描（doctor 保持磁盘现状语义，默认走扫描）。
    """
    resolvable = set()
    loaded = False
    if prefer_index:
        conn = _kd_open_index_read(store)
        if conn is not None:
            try:
                for row in conn.execute("SELECT slug, legacy_slugs FROM docs"):
                    resolvable.add(row["slug"])
                    try:
                        legacy = json.loads(row["legacy_slugs"])
                    except (TypeError, ValueError):
                        legacy = []
                    for item in legacy if isinstance(legacy, list) else []:
                        resolvable.add(str(item))
                loaded = True
            except sqlite3.Error:
                loaded = False
                resolvable = set()
            finally:
                conn.close()
    if not loaded:
        docs, _invalid = scan_docs(store)
        resolvable = {doc.slug for doc in docs}
        for doc in docs:
            resolvable.update(str(item) for item in doc.legacy_slugs)
    resolvable.update(extra_slugs)
    return resolvable


def _kd_legacy_heading_markers(body: str) -> list:
    """非代码块 ATX 标题中尾部带旧版迁移标记（`[sec_id=…]` / `[role=…]`）的行。"""
    markers = []
    for line, kind, _mermaid in _kd_iter_body_lines(body):
        if kind != "prose":
            continue
        match = _KD_ATX_HEADING_RE.match(line)
        if match is None:
            continue
        if _KD_LEGACY_HEADING_MARKER_RE.search(match.group(2)):
            markers.append(line)
    return markers


def _kd_write_warnings(store: KdStore, slug: str, doc: KdDoc) -> list:
    """write 的非阻塞 warnings[]：缺 [!卡点]、>400 字符文本墙、悬空 [[slug]]、
    标题残留旧版迁移标记。"""
    warnings = []
    classified = _kd_iter_body_lines(doc.body)
    has_callout = any(
        kind == "prose" and _KD_CALLOUT_RE.match(line)
        for line, kind, _mermaid in classified
    )
    if not has_callout:
        warnings.append(
            {
                "code": KD_WARN_MISSING_CALLOUT,
                "message": "正文缺少 `> [!卡点]` 提示块",
            }
        )
    wall_lines = [
        idx + 1
        for idx, (line, kind, _mermaid) in enumerate(classified)
        if kind == "prose" and len(line.rstrip()) > KD_TEXT_WALL_CHARS
    ]
    if wall_lines:
        warnings.append(
            {
                "code": KD_WARN_TEXT_WALL,
                "message": (
                    f"存在 >{KD_TEXT_WALL_CHARS} 字符的未断行文本墙（行: "
                    + ", ".join(str(n) for n in wall_lines[:10])
                    + "）"
                ),
                "lines": wall_lines,
            }
        )
    resolvable = _kd_doc_link_universe(
        store, extra_slugs=(slug,), prefer_index=True
    )
    dangling = [
        target
        for target in _kd_extract_wikilinks(doc.body)
        if target not in resolvable
    ]
    if dangling:
        warnings.append(
            {
                "code": KD_WARN_DANGLING_LINKS,
                "message": "存在悬空 [[slug]] 引用: " + ", ".join(dangling),
                "targets": dangling,
            }
        )
    legacy_headings = _kd_legacy_heading_markers(doc.body)
    if legacy_headings:
        warnings.append(
            {
                "code": KD_WARN_LEGACY_HEADING_MARKERS,
                "message": (
                    f"正文标题残留 {len(legacy_headings)} 处旧版迁移标记"
                    "（[sec_id=…] / [role=…]）"
                ),
                "headings": legacy_headings,
            }
        )
    return warnings


# ---- capture：append-only 捕获（0 undo 槽、不受 INTERRUPTED_OP 门控） ----


def _kd_parse_capture_input(text: str):
    """解析 `capture --from-file` 输入：可选 frontmatter（取 source_hint）+ 三小节；
    无 Core/Examples/Confusion 小节结构时整段正文视为 Core。"""
    source_hint = ""
    body = text
    stripped = text.lstrip("\ufeff")
    if stripped.startswith("---"):
        try:
            fm_raw, rest = split_frontmatter(stripped)
            fields, _raw = parse_frontmatter(
                fm_raw,
                ("source_hint", "captured_at", "target_slug", "target_k_uid"),
            )
        except KdYamlError:
            fields = None
        if fields is not None:
            if isinstance(fields.get("source_hint"), str):
                source_hint = fields["source_hint"]
            body = _norm_body_after_marker(rest)
    try:
        sections = _split_capture_sections(body)
    except KdYamlError:
        sections = {"Core": body.strip("\n"), "Examples": "", "Confusion": ""}
    return source_hint, sections["Core"], sections["Examples"], sections["Confusion"]


def _kd_capture_pending_warnings(store: KdStore, slug: str) -> list:
    """H1：任何未解决 pending undo 条目的文件集合与 slug 命名空间
    （docs/<slug>.md、captures/<slug>/**、assets/<slug>/**）相交即告警
    （绝不拒绝）；不相交不告警。"""
    doc_rel = f"docs/{slug}.md"
    prefixes = (f"captures/{slug}/", f"assets/{slug}/")
    warnings = []
    for entry in kd_undo_pending_entries(store):
        files = sorted((entry.get("files") or {}).keys())
        hits = [
            relpath
            for relpath in files
            if relpath == doc_rel or relpath.startswith(prefixes)
        ]
        if not hits:
            continue
        warnings.append(
            {
                "code": KD_WARN_PENDING_OVERLAP,
                "entry_id": entry["entry_id"],
                "op": entry.get("op", ""),
                "files": hits,
                "resolution_paths": list(KD_UNDO_RESOLUTION_PATHS),
                "message": (
                    f"未解决的 pending undo 条目 {entry['entry_id']} "
                    f"（op={entry.get('op', '')}）涉及 slug {slug} 的命名空间 "
                    f"（{', '.join(hits)}）；capture 仍已追加，请先运行 "
                    "`knowledgedock undo` 或 `knowledgedock undo --discard-pending --yes` 解决该 pending 条目"
                ),
            }
        )
    return warnings


def _kd_capture_stub_text(slug: str, title, category, k_uid: str) -> str:
    stub = KdDoc(
        slug=slug,
        k_uid=k_uid,
        title=title or slug,
        category=category or KD_DEFAULT_CATEGORY,
        tags=[],
        summary="",
        valid_for="",
        status=KD_STATUS_RAW,
        updated_at=_kd_today(),
        legacy_slugs=[],
        body="",
        raw_blocks=[],
    )
    return render_doc_text(stub)


def cmd_capture(args):
    """`knowledgedock capture <slug> --from-file <md> [--title <t>] [--category <c>]`
    或 `knowledgedock capture --delete <capture_id> [--no-undo] [--ignore-interrupted]`。"""
    store = _kd_resolve_cli_store(args)
    delete_id = getattr(args, "delete", None)
    if delete_id is not None:
        if getattr(args, "slug", None):
            raise KdUsageError("capture --delete 不接受 <slug> 位置参数")
        return _kd_capture_delete(store, delete_id, args)
    if getattr(args, "slug", None) is None:
        raise KdUsageError(
            "capture 需要 <slug> --from-file <md>，或 --delete <capture_id>"
        )
    slug = validate_slug(getattr(args, "slug", None))
    from_file = getattr(args, "from_file", None)
    if not from_file:
        raise KdUsageError("capture 需要 --from-file <md>")
    title = getattr(args, "title", None)
    category = getattr(args, "category", None)
    if category is not None:
        validate_category(category)
    input_text = _kd_read_input_text(from_file, "capture")
    source_hint, core, examples, confusion = _kd_parse_capture_input(input_text)
    captured_at = _kd_now_iso()

    warnings = []
    created_stub = False
    target_k_uid = ""
    doc_status = KD_STATUS_RAW
    capture_id = None
    lock = FileLock(store.lock_path).exclusive()
    try:
        warnings.extend(_kd_capture_pending_warnings(store, slug))
        doc_path = store.docs_dir / f"{slug}.md"
        if doc_path.exists():
            raw = doc_path.read_bytes()
            try:
                existing = parse_doc_text(raw.decode("utf-8"), slug=slug)
            except (KdYamlError, KdInvalidInputError, UnicodeDecodeError) as exc:
                raise KdInvalidInputError(
                    f"docs/{slug}.md 已存在但 frontmatter 不可解析，"
                    f"拒绝捕获（保留人类文件）: {exc}"
                )
            target_k_uid = existing.k_uid
            doc_status = existing.status
        else:
            target_k_uid = _kd_new_k_uid()
            stub_text = _kd_capture_stub_text(slug, title, category, target_k_uid)
            if _kd_create_file_exclusive(doc_path, stub_text):
                created_stub = True
                doc_status = KD_STATUS_RAW
            else:
                # O_EXCL 竞争失败：文件已被并发创建；按现有文件规则复核
                raw = doc_path.read_bytes()
                try:
                    existing = parse_doc_text(raw.decode("utf-8"), slug=slug)
                except (KdYamlError, KdInvalidInputError, UnicodeDecodeError) as exc:
                    raise KdInvalidInputError(
                        f"docs/{slug}.md 已被并发创建且不可解析，拒绝捕获: {exc}"
                    )
                target_k_uid = existing.k_uid
                doc_status = existing.status
        capture = KdCapture(
            capture_id=None,
            captured_at=captured_at,
            target_slug=slug,
            target_k_uid=target_k_uid,
            source_hint=source_hint,
            core=core,
            examples=examples,
            confusion=confusion,
            raw_blocks=[],
        )
        capture_text = render_capture_text(capture)
        slug_dir = store.captures_dir / slug
        for _attempt in range(8):
            candidate = (
                time.strftime("%Y%m%d-%H%M%S") + "-" + os.urandom(2).hex()
            )
            candidate_path = slug_dir / f"{candidate}.md"
            if _kd_create_file_exclusive(candidate_path, capture_text):
                capture_id = candidate
                break
        if capture_id is None:
            raise KdError("capture 文件名连续碰撞，未能追加 capture 文件")
    finally:
        lock.release()

    sync_warning = _kd_post_commit_sync(store)
    pending_after = count_pending_captures(store, slug)
    payload = {
        "schema_version": KD_SCHEMA_VERSION,
        "status": "OK",
        "store_root": str(store.root),
        "slug": slug,
        "capture_id": capture_id,
        "relpath": f"captures/{slug}/{capture_id}.md",
        "captured_at": captured_at,
        "target_slug": slug,
        "target_k_uid": target_k_uid,
        "source_hint": source_hint,
        "doc_relpath": f"docs/{slug}.md",
        "created_stub": created_stub,
        "doc_status": doc_status,
        "pending_captures": pending_after,
        "effective_status": derive_effective_status(doc_status, pending_after),
        "undo_slots_consumed": 0,
        "warnings": warnings,
    }
    if sync_warning:
        payload["derived_sync_warning"] = sync_warning
    return payload, KD_EXIT_OK


def _kd_locate_capture(store: KdStore, capture_id: str) -> str:
    """按 capture_id 精确定位唯一 `captures/<slug>/<capture_id>.md` 相对路径。"""
    validate_capture_id(capture_id)
    matches = []
    if store.captures_dir.is_dir():
        for slug_dir in sorted(store.captures_dir.iterdir()):
            if not slug_dir.is_dir():
                continue
            if (slug_dir / f"{capture_id}.md").is_file():
                matches.append(f"captures/{slug_dir.name}/{capture_id}.md")
    if not matches:
        raise KdNotFoundError(f"capture 不存在: {capture_id}")
    if len(matches) > 1:
        raise KdInvalidInputError(
            f"capture_id {capture_id} 命中多个 slug，存在歧义: {', '.join(matches)}"
        )
    return matches[0]


def _kd_capture_delete(store: KdStore, capture_id, args):
    relpath = _kd_locate_capture(store, str(capture_id))
    slug = relpath.split("/")[1]
    live = kd_live_sha(store, relpath)
    change = KdFileChange(
        relpath=relpath, kind=KD_FILE_KIND_DELETE, expected_sha=live
    )
    flags = _kd_mutation_flags(args)
    result = _kd_apply_with_guards(store, "capture_delete", [change], flags=flags)
    _kd_rmdir_if_empty(store.captures_dir / slug)
    sync_warning = _kd_post_commit_sync(store)

    warnings = []
    doc_path = store.docs_dir / f"{slug}.md"
    doc_status = KD_STATUS_RAW
    doc_exists = doc_path.is_file()
    if doc_exists:
        try:
            doc = parse_doc_text(doc_path.read_bytes().decode("utf-8"), slug=slug)
            doc_status = doc.status
            empty_stub = (
                doc.status == KD_STATUS_RAW
                and not doc.body.strip()
                and count_pending_captures(store, slug) == 0
            )
        except (KdYamlError, KdInvalidInputError, UnicodeDecodeError):
            empty_stub = False
        if empty_stub:
            warnings.append(
                {
                    "code": KD_WARN_EMPTY_RAW_STUB,
                    "message": (
                        f"docs/{slug}.md 成为空 raw stub（0 captures、空正文）；"
                        "可继续 knowledgedock capture 补充素材或 knowledgedock delete 清理"
                    ),
                }
            )
    pending_after = count_pending_captures(store, slug)
    payload = {
        "schema_version": KD_SCHEMA_VERSION,
        "status": "OK",
        "store_root": str(store.root),
        "slug": slug,
        "capture_id": str(capture_id),
        "relpath": relpath,
        "doc_exists": doc_exists,
        "doc_status": doc_status,
        "pending_captures": pending_after,
        "effective_status": derive_effective_status(doc_status, pending_after),
        "undo_entry_id": result["undo_entry_id"],
        "undo_state": result["undo_state"],
        "warnings": warnings,
    }
    if sync_warning:
        payload["derived_sync_warning"] = sync_warning
    return payload, KD_EXIT_OK


# ---- write：受保护文档写入（SHRINK_GUARD / consume / warnings[]） ----


def _kd_resolve_consume(store: KdStore, slug: str, consume_arg):
    """解析 `--consume <all|files>`：返回 (capture_id 列表, 删除变更列表)。"""
    if consume_arg is None:
        return [], []
    slug_dir = store.captures_dir / slug
    ids = []
    if consume_arg == "all":
        if slug_dir.is_dir():
            ids = sorted(path.name[:-3] for path in slug_dir.glob("*.md"))
    else:
        if not isinstance(consume_arg, str) or not consume_arg.strip():
            raise KdInvalidInputError("--consume 值非法：需 all 或逗号分隔的 capture_id 列表")
        for item in consume_arg.split(","):
            item = item.strip()
            if not item:
                continue
            if "/" in item:
                item = item.rsplit("/", 1)[-1]
            if item.endswith(".md"):
                item = item[:-3]
            validate_capture_id(item)
            if not (slug_dir / f"{item}.md").is_file():
                raise KdInvalidInputError(
                    f"--consume 指定的 capture 不存在: captures/{slug}/{item}.md"
                )
            if item not in ids:
                ids.append(item)
        if not ids:
            raise KdInvalidInputError("--consume 值非法：需 all 或逗号分隔的 capture_id 列表")
    changes = []
    for capture_id in ids:
        relpath = f"captures/{slug}/{capture_id}.md"
        live = kd_live_sha(store, relpath)
        if live is None:
            raise KdInvalidInputError(f"--consume 指定的 capture 不存在: {relpath}")
        changes.append(
            KdFileChange(relpath=relpath, kind=KD_FILE_KIND_DELETE, expected_sha=live)
        )
    return ids, changes


def cmd_write(args):
    """`knowledgedock write <slug> --from-file <md> (--base-sha <sha> | --create)
    [--consume <all|files>] [--allow-shrink] [--no-undo] [--ignore-interrupted]`。"""
    store = _kd_resolve_cli_store(args)
    slug = validate_slug(getattr(args, "slug", None))
    from_file = getattr(args, "from_file", None)
    if not from_file:
        raise KdUsageError("write 需要 --from-file <md>")
    base_sha = getattr(args, "base_sha", None)
    create = bool(getattr(args, "create", False))
    if create and base_sha:
        raise KdInvalidInputError("--create 与 --base-sha 互斥")
    if not create and not base_sha:
        raise KdInvalidInputError(
            "现有文档写入必须提供 --base-sha <sha>；新建文档必须提供 --create"
        )
    draft_text = _kd_read_input_text(from_file, "draft")
    draft = parse_doc_text(draft_text, slug=slug)
    doc_rel = f"docs/{slug}.md"
    live = kd_live_sha(store, doc_rel)
    existing = None
    if live is not None and not create:
        try:
            existing = parse_doc_text(
                (store.docs_dir / f"{slug}.md").read_bytes().decode("utf-8"),
                slug=slug,
            )
        except (KdYamlError, KdInvalidInputError, UnicodeDecodeError):
            existing = None
    consume_arg = getattr(args, "consume", None)
    consume_ids, consume_changes = _kd_resolve_consume(store, slug, consume_arg)
    pending_before = count_pending_captures(store, slug)
    remaining = pending_before - len(consume_ids)
    status = draft.status
    if consume_arg is not None and remaining <= 0:
        status = KD_STATUS_CURATED
    k_uid = existing.k_uid if existing is not None else draft.k_uid
    legacy = list(existing.legacy_slugs) if existing is not None else []
    for item in draft.legacy_slugs:
        if item not in legacy:
            legacy.append(item)
    raw_blocks = (
        _kd_merge_raw_blocks(existing.raw_blocks, draft.raw_blocks)
        if existing is not None
        else list(draft.raw_blocks)
    )
    new_doc = KdDoc(
        slug=slug,
        k_uid=k_uid,
        title=draft.title,
        category=draft.category,
        tags=list(draft.tags),
        summary=draft.summary,
        valid_for=draft.valid_for,
        status=status,
        updated_at=_kd_today(),
        legacy_slugs=legacy,
        body=draft.body,
        raw_blocks=raw_blocks,
    )
    new_text = render_doc_text(new_doc)
    if create:
        doc_change = KdFileChange(
            relpath=doc_rel, kind=KD_FILE_KIND_CREATE, post_text=new_text
        )
    else:
        doc_change = KdFileChange(
            relpath=doc_rel,
            kind=KD_FILE_KIND_REPLACE,
            expected_sha=base_sha,
            post_text=new_text,
        )
    flags = _kd_mutation_flags(args)
    flags["allow_shrink"] = bool(getattr(args, "allow_shrink", False))
    guards = [(KD_GUARD_SHRINK, _kd_guard_shrink_for(slug, flags["allow_shrink"]))]
    result = _kd_apply_with_guards(
        store, "write", [doc_change, *consume_changes], guards=guards, flags=flags
    )
    if consume_ids:
        _kd_rmdir_if_empty(store.captures_dir / slug)
    sync_warning = _kd_post_commit_sync(store)
    pending_after = count_pending_captures(store, slug)
    warnings = _kd_write_warnings(store, slug, new_doc)
    payload = {
        "schema_version": KD_SCHEMA_VERSION,
        "status": "OK",
        "store_root": str(store.root),
        "slug": slug,
        "relpath": doc_rel,
        "created": bool(create),
        "k_uid": k_uid,
        "doc_status": status,
        "effective_status": derive_effective_status(status, pending_after),
        "pending_captures": pending_after,
        "consumed_captures": consume_ids,
        "file_sha256": doc_change.intended_post_sha,
        "undo_entry_id": result["undo_entry_id"],
        "undo_state": result["undo_state"],
        "warnings": warnings,
    }
    if sync_warning:
        payload["derived_sync_warning"] = sync_warning
    return payload, KD_EXIT_OK


# ---- book：create（O_EXCL 非门控）/ update|add|reorder|remove|delete（门控） ----


def _kd_book_single_change(store: KdStore, book_id: str, args, *, kind: str, post_text=None):
    """解析 book 单文件编辑的凭据（--base-sha 或 --yes --plan-token）并返回
    (KdFileChange, plan_token|None)；凭据缺失/非法按契约 fail closed。"""
    relpath = f"books/{book_id}.md"
    path = store.books_dir / f"{book_id}.md"
    if not path.is_file():
        raise KdNotFoundError(f"书籍不存在: {book_id}")
    live = file_sha256(path)
    base_sha = getattr(args, "base_sha", None)
    plan_token_text = getattr(args, "plan_token", None)
    yes = bool(getattr(args, "yes", False))
    if base_sha and plan_token_text:
        raise KdInvalidInputError("--base-sha 与 --plan-token 互斥")
    token_arg = None
    if base_sha:
        expected = base_sha
    elif plan_token_text:
        if not yes:
            raise KdUsageError("--plan-token 应用需要显式 --yes")
        token = _kd_decode_plan_token(plan_token_text)
        if set(token) != {relpath}:
            raise KdStaleBaseError(
                f"STALE_BASE: plan_token 目标集合与 books/{book_id}.md 不符"
            )
        expected = token[relpath]
        if not isinstance(expected, str):
            raise KdStaleBaseError(
                f"STALE_BASE: plan_token 中 {relpath} 缺失（期望 SHA）"
            )
        token_arg = token
    else:
        raise KdInvalidInputError(
            "book 编辑需要 --base-sha <sha> 或 --yes --plan-token <tok>（先 --dry-run）"
        )
    if kind == KD_FILE_KIND_DELETE:
        change = KdFileChange(
            relpath=relpath, kind=KD_FILE_KIND_DELETE, expected_sha=expected
        )
    else:
        change = KdFileChange(
            relpath=relpath,
            kind=KD_FILE_KIND_REPLACE,
            expected_sha=expected,
            post_text=post_text,
        )
    return change, token_arg, live


def _kd_book_dry_run(store: KdStore, book_id: str, action: str, live: str):
    relpath = f"books/{book_id}.md"
    token = {relpath: live}
    return {
        "schema_version": KD_SCHEMA_VERSION,
        "status": "OK",
        "store_root": str(store.root),
        "book_id": book_id,
        "action": action,
        "relpath": relpath,
        "dry_run": True,
        "plan_token": _kd_encode_plan_token(token),
        "targets": [relpath],
    }, KD_EXIT_OK


def _kd_book_result(store: KdStore, book_id: str, action: str, relpath: str, result: dict):
    payload = {
        "schema_version": KD_SCHEMA_VERSION,
        "status": "OK",
        "store_root": str(store.root),
        "book_id": book_id,
        "action": action,
        "relpath": relpath,
        "undo_entry_id": result["undo_entry_id"],
        "undo_state": result["undo_state"],
    }
    sync_warning = _kd_post_commit_sync(store)
    if sync_warning:
        payload["derived_sync_warning"] = sync_warning
    return payload, KD_EXIT_OK


def cmd_book(args):
    """`knowledgedock book create <book_id> --from-file <md>` 或
    `knowledgedock book <update|add|reorder|remove|delete> <book_id> [--from-file <md>]
    (--base-sha <sha> | --plan-token <tok>) [--dry-run] [--yes]
    [--no-undo] [--ignore-interrupted]`。"""
    store = _kd_resolve_cli_store(args)
    action = getattr(args, "book_action", None)
    if action not in ("create", "update", "add", "reorder", "remove", "delete"):
        raise KdUsageError(f"未知 book 动作: {action!r}")
    book_id = validate_slug(getattr(args, "book_id", None))
    relpath = f"books/{book_id}.md"
    path = store.books_dir / f"{book_id}.md"
    if action == "create":
        from_file = getattr(args, "from_file", None)
        if not from_file:
            raise KdUsageError("book create 需要 --from-file <md>")
        draft_text = _kd_read_input_text(from_file, "book draft")
        parse_book_text(draft_text, book_id=book_id)
        change = KdFileChange(
            relpath=relpath, kind=KD_FILE_KIND_CREATE, post_text=draft_text
        )
        flags = _kd_mutation_flags(args)
        # book create 仅跳过 INTERRUPTED_OP 门控（O_EXCL 语义由 create 变更的
        # SHA_PLAN 守卫 + O_CREAT|O_EXCL 落盘共同保证）；其余守卫与 undo 环照常。
        flags["ignore_interrupted"] = True
        result = _kd_apply_with_guards(store, "book", [change], flags=flags)
        payload = {
            "schema_version": KD_SCHEMA_VERSION,
            "status": "OK",
            "store_root": str(store.root),
            "book_id": book_id,
            "action": "create",
            "relpath": relpath,
            "created": True,
            "file_sha256": sha256_text(draft_text),
            "undo_entry_id": result["undo_entry_id"],
            "undo_state": result["undo_state"],
        }
        sync_warning = _kd_post_commit_sync(store)
        if sync_warning:
            payload["derived_sync_warning"] = sync_warning
        return payload, KD_EXIT_OK
    if not path.is_file():
        raise KdNotFoundError(f"书籍不存在: {book_id}")
    live = file_sha256(path)
    dry_run = bool(getattr(args, "dry_run", False))
    if dry_run:
        return _kd_book_dry_run(store, book_id, action, live)
    if action == "delete":
        change, token_arg, _live = _kd_book_single_change(
            store, book_id, args, kind=KD_FILE_KIND_DELETE
        )
    else:
        from_file = getattr(args, "from_file", None)
        if not from_file:
            raise KdUsageError(f"book {action} 需要 --from-file <md>")
        raw = path.read_bytes()
        existing_book = parse_book_text(raw.decode("utf-8"), book_id=book_id)
        draft_text = _kd_read_input_text(from_file, "book draft")
        draft_book = parse_book_text(draft_text, book_id=book_id)
        draft_book.raw_blocks = _kd_merge_raw_blocks(
            existing_book.raw_blocks, draft_book.raw_blocks
        )
        new_text = render_book_text(draft_book)
        change, token_arg, _live = _kd_book_single_change(
            store, book_id, args, kind=KD_FILE_KIND_REPLACE, post_text=new_text
        )
    flags = _kd_mutation_flags(args)
    result = _kd_apply_with_guards(
        store, "book", [change], plan_token=token_arg, flags=flags
    )
    return _kd_book_result(store, book_id, action, relpath, result)


# ---- category：分类中文标签（categories.json v1；list/set/remove 全 fail-closed） ----


def _kd_plan_category_change(store: KdStore, action: str, category: str, label):
    """锁内重建 categories.json 变更计划（fail-closed 单次读取快照在锁内完成）：
    解析与 base SHA 来自同一批 bytes；以该 live SHA 构造 create/replace
    `KdFileChange`；remove 缺失键 → NOT_FOUND（0 写入）。"""
    relpath = KD_CATEGORIES_JSON
    overrides, existing_sha = kd_read_categories_snapshot(store)
    if action == "set":
        overrides[category] = label
    else:
        if category not in overrides:
            raise KdNotFoundError(
                f"{KD_CATEGORIES_JSON} 中不存在分类标签: {category}"
                "（运行 knowledgedock category list 查看）"
            )
        del overrides[category]
    text = kd_render_categories_text(overrides)
    if existing_sha is None:
        change = KdFileChange(
            relpath=relpath, kind=KD_FILE_KIND_CREATE, post_text=text
        )
    else:
        change = KdFileChange(
            relpath=relpath,
            kind=KD_FILE_KIND_REPLACE,
            expected_sha=existing_sha,
            post_text=text,
        )
    summary = {
        "relpath": relpath,
        "category": category,
        "file_sha256": change.intended_post_sha,
    }
    if action == "set":
        summary["label"] = label
    return [change], summary, None


def _kd_category_list_payload(store: KdStore, overrides: dict) -> dict:
    merged = dict(KD_DEFAULT_CATEGORY_LABELS)
    merged.update(overrides)
    categories = [
        {
            "category": key,
            "label": kd_category_label(merged, key),
            "custom": key in overrides,
        }
        for key in sorted(merged)
    ]
    return {
        "schema_version": KD_SCHEMA_VERSION,
        "status": "OK",
        "store_root": str(store.root),
        "action": "list",
        "categories": categories,
        "count": len(categories),
    }


def cmd_category(args):
    """`knowledgedock category list` / `knowledgedock category set <category> <label>` /
    `knowledgedock category remove <category>` [--no-undo] [--ignore-interrupted]。

    list 只读但同样 fail-closed（损坏 / 高版本 categories.json → exit 7 / 6）；
    set/remove 经 `_kd_apply_with_guards`（`prepare` 锁内解析并构造变更）。
    """
    store = _kd_resolve_cli_store(args)
    action = getattr(args, "category_action", None)
    category = getattr(args, "category", None)
    label = getattr(args, "label", None)
    if action not in ("list", "set", "remove"):
        raise KdUsageError(f"未知 category 动作: {action!r}")
    if action == "list":
        if category is not None or label is not None:
            raise KdUsageError("category list 不接受额外参数")
        overrides, _live_sha = kd_read_categories_snapshot(store)
        return _kd_category_list_payload(store, overrides), KD_EXIT_OK
    if category is None:
        raise KdUsageError(f"category {action} 需要 <category>")
    slug = validate_category(category)
    if action == "set":
        if label is None:
            raise KdUsageError("category set 需要 <label>")
        kd_validate_category_label(label)
    elif label is not None:
        raise KdUsageError("category remove 不接受 <label>")
    state = {}
    result = _kd_apply_with_guards(
        store,
        "category",
        None,
        flags=_kd_mutation_flags(args),
        prepare=_kd_make_plan_prepare(
            lambda current: _kd_plan_category_change(current, action, slug, label),
            state,
        ),
    )
    summary = state["summary"]
    payload = {
        "schema_version": KD_SCHEMA_VERSION,
        "status": "OK",
        "store_root": str(store.root),
        "action": action,
        "category": summary["category"],
        "relpath": summary["relpath"],
        "file_sha256": summary["file_sha256"],
        "undo_entry_id": result["undo_entry_id"],
        "undo_state": result["undo_state"],
    }
    if action == "set":
        payload["label"] = summary["label"]
    sync_warning = _kd_post_commit_sync(store)
    if sync_warning:
        payload["derived_sync_warning"] = sync_warning
    return payload, KD_EXIT_OK


# ---- 多文件变更计划构建：rename / merge / delete ----


def _kd_plan_asset_moves(store: KdStore, old_slug: str, new_slug: str):
    """assets/<old_slug>/** → assets/<new_slug>/**（二进制安全 create/delete 对）。"""
    src_dir = store.assets_dir / old_slug
    changes = []
    moved = []
    if not src_dir.is_dir():
        return changes, moved
    for path in sorted(src_dir.rglob("*")):
        if not path.is_file():
            continue
        rel_inside = path.relative_to(src_dir).as_posix()
        old_rel = f"assets/{old_slug}/{rel_inside}"
        new_rel = f"assets/{new_slug}/{rel_inside}"
        if (store.root / new_rel).exists():
            raise KdInvalidInputError(f"目标资产已存在，拒绝覆盖: {new_rel}")
        raw = path.read_bytes()
        changes.append(
            KdFileChange(relpath=new_rel, kind=KD_FILE_KIND_CREATE, post_bytes=raw)
        )
        changes.append(
            KdFileChange(
                relpath=old_rel,
                kind=KD_FILE_KIND_DELETE,
                expected_sha=hashlib.sha256(raw).hexdigest(),
            )
        )
        moved.append({"from": old_rel, "to": new_rel})
    return changes, moved


def _kd_plan_capture_moves(store: KdStore, old_slug: str, new_slug: str, new_k_uid):
    """captures/<old_slug>/*.md → captures/<new_slug>/*.md（更新 target_slug +
    target_k_uid 与正文链接；无效 capture 原样搬迁）。"""
    src_dir = store.captures_dir / old_slug
    changes = []
    moved = []
    if not src_dir.is_dir():
        return changes, moved
    for path in sorted(src_dir.glob("*.md")):
        capture_id = path.name[:-3]
        old_rel = f"captures/{old_slug}/{path.name}"
        new_rel = f"captures/{new_slug}/{path.name}"
        if (store.root / new_rel).exists():
            raise KdInvalidInputError(f"目标 capture 已存在，拒绝覆盖: {new_rel}")
        raw = path.read_bytes()
        new_text = None
        if KD_CAPTURE_STEM_RE.fullmatch(capture_id):
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                text = None
            if text is not None:
                rewritten, _hits = _kd_rewrite_capture_text(
                    text,
                    capture_id,
                    old_slug,
                    new_slug,
                    new_target_slug=new_slug,
                    new_k_uid=new_k_uid,
                )
                new_text = rewritten
        if new_text is not None:
            changes.append(
                KdFileChange(relpath=new_rel, kind=KD_FILE_KIND_CREATE, post_text=new_text)
            )
        else:
            changes.append(
                KdFileChange(relpath=new_rel, kind=KD_FILE_KIND_CREATE, post_bytes=raw)
            )
        changes.append(
            KdFileChange(
                relpath=old_rel,
                kind=KD_FILE_KIND_DELETE,
                expected_sha=hashlib.sha256(raw).hexdigest(),
            )
        )
        moved.append({"from": old_rel, "to": new_rel})
    return changes, moved


def _kd_plan_capture_deletes(store: KdStore, slug: str):
    changes = []
    deleted = []
    slug_dir = store.captures_dir / slug
    if not slug_dir.is_dir():
        return changes, deleted
    for path in sorted(slug_dir.glob("*.md")):
        relpath = f"captures/{slug}/{path.name}"
        changes.append(
            KdFileChange(
                relpath=relpath,
                kind=KD_FILE_KIND_DELETE,
                expected_sha=hashlib.sha256(path.read_bytes()).hexdigest(),
            )
        )
        deleted.append(relpath)
    return changes, deleted


def _kd_plan_capture_link_rewrites(store: KdStore, old_slug: str, new_slug: str, skip_slugs=()):
    """其余 slug 的 capture 正文链接重写（target_slug 保持不变）。"""
    changes = []
    rewritten = []
    if not store.captures_dir.is_dir():
        return changes, rewritten
    skip = set(skip_slugs)
    for slug_dir in sorted(store.captures_dir.iterdir()):
        if not slug_dir.is_dir() or slug_dir.name in skip:
            continue
        for path in sorted(slug_dir.glob("*.md")):
            capture_id = path.name[:-3]
            if not KD_CAPTURE_STEM_RE.fullmatch(capture_id):
                continue
            raw = path.read_bytes()
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            new_text, _hits = _kd_rewrite_capture_text(
                text, capture_id, old_slug, new_slug
            )
            if new_text is None:
                continue
            relpath = f"captures/{slug_dir.name}/{path.name}"
            changes.append(
                KdFileChange(
                    relpath=relpath,
                    kind=KD_FILE_KIND_REPLACE,
                    expected_sha=hashlib.sha256(raw).hexdigest(),
                    post_text=new_text,
                )
            )
            rewritten.append(relpath)
    return changes, rewritten


def _kd_plan_inbound_rewrites(store: KdStore, old_slug: str, new_slug: str, skip_doc_slugs=()):
    """入链 docs + books 的链接/资产路径重写（跳过 skip_doc_slugs）。"""
    changes = []
    docs_rewritten = []
    books_rewritten = []
    skip = set(skip_doc_slugs)
    docs, _invalid_docs = scan_docs(store)
    for doc in docs:
        if doc.slug in skip:
            continue
        relpath = f"docs/{doc.slug}.md"
        raw = (store.docs_dir / f"{doc.slug}.md").read_bytes()
        new_text, _hits = _kd_rewrite_doc_text(
            raw.decode("utf-8"), doc.slug, old_slug, new_slug
        )
        if new_text is None:
            continue
        changes.append(
            KdFileChange(
                relpath=relpath,
                kind=KD_FILE_KIND_REPLACE,
                expected_sha=hashlib.sha256(raw).hexdigest(),
                post_text=new_text,
            )
        )
        docs_rewritten.append(relpath)
    books, _invalid_books = scan_books(store)
    for book in books:
        relpath = f"books/{book.book_id}.md"
        raw = (store.books_dir / f"{book.book_id}.md").read_bytes()
        new_text, _hits = _kd_rewrite_book_text(
            raw.decode("utf-8"), book.book_id, old_slug, new_slug
        )
        if new_text is None:
            continue
        changes.append(
            KdFileChange(
                relpath=relpath,
                kind=KD_FILE_KIND_REPLACE,
                expected_sha=hashlib.sha256(raw).hexdigest(),
                post_text=new_text,
            )
        )
        books_rewritten.append(relpath)
    return changes, docs_rewritten, books_rewritten


def _kd_plan_rename(store: KdStore, old_slug: str, new_slug: str):
    old_rel = f"docs/{old_slug}.md"
    new_rel = f"docs/{new_slug}.md"
    old_path = store.docs_dir / f"{old_slug}.md"
    if not old_path.is_file():
        raise KdNotFoundError(f"文档不存在: {old_slug}")
    if (store.docs_dir / f"{new_slug}.md").exists():
        raise KdStaleBaseError(f"STALE_BASE: 目标 slug 已存在: {new_slug}")
    old_raw = old_path.read_bytes()
    old_sha = hashlib.sha256(old_raw).hexdigest()
    old_doc = parse_doc_text(old_raw.decode("utf-8"), slug=old_slug)
    legacy = list(old_doc.legacy_slugs)
    if old_slug not in legacy:
        legacy.append(old_slug)
    body, _hits = _kd_rewrite_links_in_text(old_doc.body, old_slug, new_slug)
    new_doc = KdDoc(
        slug=new_slug,
        k_uid=old_doc.k_uid,
        title=old_doc.title,
        category=old_doc.category,
        tags=list(old_doc.tags),
        summary=old_doc.summary,
        valid_for=old_doc.valid_for,
        status=old_doc.status,
        updated_at=old_doc.updated_at,
        legacy_slugs=legacy,
        body=body,
        raw_blocks=list(old_doc.raw_blocks),
    )
    changes = [
        KdFileChange(
            relpath=new_rel, kind=KD_FILE_KIND_CREATE, post_text=render_doc_text(new_doc)
        ),
        KdFileChange(
            relpath=old_rel, kind=KD_FILE_KIND_DELETE, expected_sha=old_sha
        ),
    ]
    inbound_changes, docs_rewritten, books_rewritten = _kd_plan_inbound_rewrites(
        store, old_slug, new_slug, skip_doc_slugs=(old_slug,)
    )
    changes.extend(inbound_changes)
    cap_changes, moved_captures = _kd_plan_capture_moves(
        store, old_slug, new_slug, old_doc.k_uid
    )
    changes.extend(cap_changes)
    cap_link_changes, rewritten_captures = _kd_plan_capture_link_rewrites(
        store, old_slug, new_slug, skip_slugs=(old_slug,)
    )
    changes.extend(cap_link_changes)
    asset_changes, moved_assets = _kd_plan_asset_moves(store, old_slug, new_slug)
    changes.extend(asset_changes)
    summary = {
        "old_slug": old_slug,
        "new_slug": new_slug,
        "legacy_slugs": legacy,
        "rewritten_docs": docs_rewritten,
        "rewritten_books": books_rewritten,
        "rewritten_captures": rewritten_captures,
        "moved_captures": moved_captures,
        "moved_assets": moved_assets,
    }
    return changes, summary, {}


def _kd_plan_merge(
    store: KdStore,
    src_slug: str,
    dst_slug: str,
    draft_text: str,
    move_captures: bool,
    consume: bool,
):
    src_path = store.docs_dir / f"{src_slug}.md"
    dst_path = store.docs_dir / f"{dst_slug}.md"
    if not src_path.is_file():
        raise KdNotFoundError(f"源文档不存在: {src_slug}")
    if not dst_path.is_file():
        raise KdNotFoundError(f"目标文档不存在: {dst_slug}")
    src_raw = src_path.read_bytes()
    src_doc = parse_doc_text(src_raw.decode("utf-8"), slug=src_slug)
    dst_raw = dst_path.read_bytes()
    dst_doc = parse_doc_text(dst_raw.decode("utf-8"), slug=dst_slug)
    draft = parse_doc_text(draft_text, slug=dst_slug)
    body, _hits = _kd_rewrite_links_in_text(draft.body, src_slug, dst_slug)
    legacy = list(dst_doc.legacy_slugs)
    for candidate in [src_slug, *src_doc.legacy_slugs]:
        if candidate not in legacy:
            legacy.append(candidate)
    merged = KdDoc(
        slug=dst_slug,
        k_uid=dst_doc.k_uid,
        title=draft.title,
        category=draft.category,
        tags=list(draft.tags),
        summary=draft.summary,
        valid_for=draft.valid_for,
        status=draft.status,
        updated_at=_kd_today(),
        legacy_slugs=legacy,
        body=body,
        raw_blocks=_kd_merge_raw_blocks(dst_doc.raw_blocks, draft.raw_blocks),
    )
    changes = [
        KdFileChange(
            relpath=f"docs/{dst_slug}.md",
            kind=KD_FILE_KIND_REPLACE,
            expected_sha=hashlib.sha256(dst_raw).hexdigest(),
            post_text=render_doc_text(merged),
        ),
        KdFileChange(
            relpath=f"docs/{src_slug}.md",
            kind=KD_FILE_KIND_DELETE,
            expected_sha=hashlib.sha256(src_raw).hexdigest(),
        ),
    ]
    summary = {
        "src_slug": src_slug,
        "dst_slug": dst_slug,
        "legacy_slugs": legacy,
        "moved_captures": [],
        "consumed_captures": [],
        "moved_assets": [],
        "rewritten_docs": [],
        "rewritten_books": [],
        "rewritten_captures": [],
    }
    if move_captures:
        cap_changes, moved = _kd_plan_capture_moves(
            store, src_slug, dst_slug, dst_doc.k_uid
        )
        changes.extend(cap_changes)
        summary["moved_captures"] = moved
    elif consume:
        cap_changes, consumed = _kd_plan_capture_deletes(store, src_slug)
        changes.extend(cap_changes)
        summary["consumed_captures"] = consumed
    inbound_changes, docs_rewritten, books_rewritten = _kd_plan_inbound_rewrites(
        store, src_slug, dst_slug, skip_doc_slugs=(src_slug, dst_slug)
    )
    changes.extend(inbound_changes)
    summary["rewritten_docs"] = docs_rewritten
    summary["rewritten_books"] = books_rewritten
    cap_link_changes, rewritten_captures = _kd_plan_capture_link_rewrites(
        store, src_slug, dst_slug, skip_slugs=(src_slug,)
    )
    changes.extend(cap_link_changes)
    summary["rewritten_captures"] = rewritten_captures
    asset_changes, moved_assets = _kd_plan_asset_moves(store, src_slug, dst_slug)
    changes.extend(asset_changes)
    summary["moved_assets"] = moved_assets
    return changes, summary, {}


def _kd_collect_surviving_texts(store: KdStore, exclude_doc_slug: str) -> list:
    """delete 后仍存活的源文本集合（判定 assets/<slug>/** 是否被其他文件引用）：

    - docs：排除被删文档；**无效人类文件按原始文本计入**（解析失败不得漏算，
      否则其引用的资产会被误判独占而删除）；
    - books：仅计入 delete 后仍保留的条目（gloss/display）与 intro；本次会被
      自动裁剪的条目（target_slug == 被删 slug）不计；无效人类书籍整段原始
      文本计入；
    - captures：排除被删 slug 的 capture 目录（随删除消失），其余 capture
      原始文本计入。"""
    texts = []
    if store.docs_dir.is_dir():
        for path in sorted(store.docs_dir.glob("*.md")):
            slug = path.name[:-3]
            if slug == exclude_doc_slug:
                continue
            try:
                texts.append(path.read_bytes().decode("utf-8", "ignore"))
            except OSError:
                continue
    if store.books_dir.is_dir():
        for path in sorted(store.books_dir.glob("*.md")):
            book_id = path.name[:-3]
            try:
                raw_bytes = path.read_bytes()
            except OSError:
                continue
            # 严格 UTF-8 判定有效性（与 scan_books 同口径）：解码失败的书在真实
            # delete 计划中不被裁剪，其原始（有损）文本仍须保守计入引用。
            try:
                raw_text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                texts.append(raw_bytes.decode("utf-8", "ignore"))
                continue
            try:
                book = parse_book_text(raw_text, book_id=book_id)
            except (KdYamlError, KdInvalidInputError):
                texts.append(raw_text)  # 无效人类书籍：整段原始文本保守计入
                continue
            texts.append(book.intro)
            for part_title, entries in book.parts:
                if part_title:
                    texts.append(part_title)  # delete 保留并重发分段标题
                for entry in entries:
                    if entry.target_slug == exclude_doc_slug:
                        continue  # 将被 delete 自动裁剪的条目不计入存活引用
                    texts.append(entry.gloss)
                    texts.append(entry.display)
    if store.captures_dir.is_dir():
        for slug_dir in sorted(store.captures_dir.iterdir()):
            if not slug_dir.is_dir() or slug_dir.name == exclude_doc_slug:
                continue
            for path in sorted(slug_dir.glob("*.md")):
                try:
                    texts.append(path.read_bytes().decode("utf-8", "ignore"))
                except OSError:
                    continue
    return texts


def _kd_plan_delete(store: KdStore, slug: str):
    doc_path = store.docs_dir / f"{slug}.md"
    if not doc_path.is_file():
        raise KdNotFoundError(f"文档不存在: {slug}")
    raw = doc_path.read_bytes()
    parse_doc_text(raw.decode("utf-8"), slug=slug)
    doc_rel = f"docs/{slug}.md"
    changes = [
        KdFileChange(
            relpath=doc_rel,
            kind=KD_FILE_KIND_DELETE,
            expected_sha=hashlib.sha256(raw).hexdigest(),
        )
    ]
    summary = {
        "slug": slug,
        "doc_relpath": doc_rel,
        "captures": [],
        "exclusive_assets": [],
        "left_assets": [],
        "impacted_books": [],
        "pruned_books": [],
        "degenerate_books": [],
        "inbound_docs": [],
    }
    cap_changes, deleted_captures = _kd_plan_capture_deletes(store, slug)
    changes.extend(cap_changes)
    summary["captures"] = deleted_captures
    asset_dir = store.assets_dir / slug
    if asset_dir.is_dir():
        surviving_texts = _kd_collect_surviving_texts(store, exclude_doc_slug=slug)
        for path in sorted(asset_dir.rglob("*")):
            if not path.is_file():
                continue
            relpath = f"assets/{slug}/{path.relative_to(asset_dir).as_posix()}"
            if any(relpath in text for text in surviving_texts):
                summary["left_assets"].append(relpath)
                continue
            changes.append(
                KdFileChange(
                    relpath=relpath,
                    kind=KD_FILE_KIND_DELETE,
                    expected_sha=hashlib.sha256(path.read_bytes()).hexdigest(),
                )
            )
            summary["exclusive_assets"].append(relpath)
    books, _invalid_books = scan_books(store)
    for book in books:
        relpath = f"books/{book.book_id}.md"
        book_text = _kd_book_link_text(book)
        links = set(_kd_extract_wikilinks(book_text))
        has_entry = any(
            entry.target_slug == slug
            for _part_title, entries in book.parts
            for entry in entries
        )
        if slug in links or has_entry:
            summary["impacted_books"].append(book.book_id)
        if not has_entry:
            continue
        new_parts = []
        for part_title, entries in book.parts:
            kept = [entry for entry in entries if entry.target_slug != slug]
            new_parts.append((part_title, kept))
        chapters = sum(len(entries) for _part_title, entries in new_parts)
        book.parts = new_parts
        book_raw = (store.books_dir / f"{book.book_id}.md").read_bytes()
        changes.append(
            KdFileChange(
                relpath=relpath,
                kind=KD_FILE_KIND_REPLACE,
                expected_sha=hashlib.sha256(book_raw).hexdigest(),
                post_text=render_book_text(book),
            )
        )
        summary["pruned_books"].append({"book_id": book.book_id, "chapters": chapters})
        if chapters <= 1:
            summary["degenerate_books"].append(
                {"book_id": book.book_id, "chapters": chapters}
            )
    docs, _invalid_docs = scan_docs(store)
    for other in docs:
        if other.slug == slug:
            continue
        if slug in set(_kd_extract_wikilinks(other.body)):
            summary["inbound_docs"].append(
                {"slug": other.slug, "relpath": f"docs/{other.slug}.md"}
            )
    # 只读受影响目标（入链 docs + impacted books）也纳入 token：外部改动它们
    # 同样使计划失效（STALE_BASE，0 写入）。
    extra_targets = {}
    for item in summary["inbound_docs"]:
        rel = item["relpath"]
        extra_targets[rel] = kd_live_sha(store, rel)
    for book_id in summary["impacted_books"]:
        rel = f"books/{book_id}.md"
        extra_targets[rel] = kd_live_sha(store, rel)
    return changes, summary, extra_targets


# ---- rename / merge / delete 子命令 ----


def cmd_rename(args):
    """`knowledgedock rename <old_slug> <new_slug> [--dry-run] [--yes --plan-token <tok>]
    [--no-undo] [--ignore-interrupted]`。"""
    store = _kd_resolve_cli_store(args)
    old_slug = validate_slug(getattr(args, "old_slug", None))
    new_slug = validate_slug(getattr(args, "new_slug", None))
    if old_slug == new_slug:
        raise KdInvalidInputError("rename 的 old_slug 与 new_slug 相同")
    dry_run = bool(getattr(args, "dry_run", False))
    plan_token_text = getattr(args, "plan_token", None)
    yes = bool(getattr(args, "yes", False))
    flags = _kd_mutation_flags(args)
    if dry_run:
        changes, summary, extra_targets = _kd_plan_rename(store, old_slug, new_slug)
        token = _kd_plan_token_from_plan(changes, extra_targets)
        return _kd_plan_payload(store, summary, token), KD_EXIT_OK
    if not plan_token_text or not yes:
        raise KdUsageError(
            "rename 应用需要 --yes --plan-token <tok>（先 --dry-run 获取 plan_token）"
        )
    token = _kd_decode_plan_token(plan_token_text)
    state = {}
    result = _kd_apply_with_guards(
        store,
        "rename",
        None,
        plan_token=token,
        flags=flags,
        prepare=_kd_make_plan_prepare(
            lambda current: _kd_plan_rename(current, old_slug, new_slug), state
        ),
    )
    summary = state["summary"]
    _kd_prune_empty_dirs(store.captures_dir / old_slug)
    _kd_prune_empty_dirs(store.assets_dir / old_slug)
    payload = {
        "schema_version": KD_SCHEMA_VERSION,
        "status": "OK",
        "store_root": str(store.root),
        "undo_entry_id": result["undo_entry_id"],
        "undo_state": result["undo_state"],
    }
    payload.update(summary)
    sync_warning = _kd_post_commit_sync(store)
    if sync_warning:
        payload["derived_sync_warning"] = sync_warning
    return payload, KD_EXIT_OK


def cmd_merge(args):
    """`knowledgedock merge <src> <dst> --from-file <md> [--move-captures | --consume]
    [--dry-run] [--yes --plan-token <tok>] [--no-undo] [--ignore-interrupted]`。"""
    store = _kd_resolve_cli_store(args)
    src_slug = validate_slug(getattr(args, "src_slug", None))
    dst_slug = validate_slug(getattr(args, "dst_slug", None))
    if src_slug == dst_slug:
        raise KdInvalidInputError("merge 的 src 与 dst 不能相同")
    from_file = getattr(args, "from_file", None)
    if not from_file:
        raise KdUsageError("merge 需要 --from-file <md>")
    move_captures = bool(getattr(args, "move_captures", False))
    consume = bool(getattr(args, "consume", False))
    if move_captures and consume:
        raise KdInvalidInputError("--move-captures 与 --consume 互斥")
    draft_text = _kd_read_input_text(from_file, "merge draft")
    dry_run = bool(getattr(args, "dry_run", False))
    plan_token_text = getattr(args, "plan_token", None)
    yes = bool(getattr(args, "yes", False))
    flags = _kd_mutation_flags(args)
    if dry_run:
        _kd_raise_if_pending_captures(store, src_slug, move_captures, consume)
        changes, summary, extra_targets = _kd_plan_merge(
            store, src_slug, dst_slug, draft_text, move_captures, consume
        )
        token = _kd_plan_token_from_plan(changes, extra_targets)
        return _kd_plan_payload(store, summary, token), KD_EXIT_OK
    if not plan_token_text or not yes:
        raise KdUsageError(
            "merge 应用需要 --yes --plan-token <tok>（先 --dry-run 获取 plan_token）"
        )
    token = _kd_decode_plan_token(plan_token_text)
    guards = []
    if not move_captures and not consume:
        guards.append(
            (KD_GUARD_PENDING_CAPTURES, _kd_guard_pending_captures_for(src_slug))
        )
    state = {}
    result = _kd_apply_with_guards(
        store,
        "merge",
        None,
        guards=guards,
        plan_token=token,
        flags=flags,
        prepare=_kd_make_plan_prepare(
            lambda current: _kd_plan_merge(
                current, src_slug, dst_slug, draft_text, move_captures, consume
            ),
            state,
        ),
    )
    summary = state["summary"]
    _kd_prune_empty_dirs(store.captures_dir / src_slug)
    _kd_prune_empty_dirs(store.assets_dir / src_slug)
    payload = {
        "schema_version": KD_SCHEMA_VERSION,
        "status": "OK",
        "store_root": str(store.root),
        "undo_entry_id": result["undo_entry_id"],
        "undo_state": result["undo_state"],
    }
    payload.update(summary)
    sync_warning = _kd_post_commit_sync(store)
    if sync_warning:
        payload["derived_sync_warning"] = sync_warning
    return payload, KD_EXIT_OK


def cmd_delete(args):
    """`knowledgedock delete <slug> [--dry-run] [--yes --plan-token <tok>]
    [--no-undo] [--ignore-interrupted]`。"""
    store = _kd_resolve_cli_store(args)
    target = str(getattr(args, "target", "") or "")
    if target == "index":
        raise KdInvalidInputError(
            "不能删除保留名 index；派生索引请用 knowledgedock index --rebuild"
        )
    slug = validate_slug(target)
    dry_run = bool(getattr(args, "dry_run", False))
    plan_token_text = getattr(args, "plan_token", None)
    yes = bool(getattr(args, "yes", False))
    flags = _kd_mutation_flags(args)
    if dry_run:
        changes, summary, extra_targets = _kd_plan_delete(store, slug)
        token = _kd_plan_token_from_plan(changes, extra_targets)
        return _kd_plan_payload(store, summary, token), KD_EXIT_OK
    if not plan_token_text or not yes:
        raise KdUsageError(
            "delete 应用需要 --yes --plan-token <tok>（先 --dry-run 获取 plan_token）"
        )
    token = _kd_decode_plan_token(plan_token_text)
    state = {}
    result = _kd_apply_with_guards(
        store,
        "delete",
        None,
        plan_token=token,
        flags=flags,
        prepare=_kd_make_plan_prepare(
            lambda current: _kd_plan_delete(current, slug), state
        ),
    )
    summary = state["summary"]
    _kd_prune_empty_dirs(store.captures_dir / slug)
    _kd_prune_empty_dirs(store.assets_dir / slug)
    payload = {
        "schema_version": KD_SCHEMA_VERSION,
        "status": "OK",
        "store_root": str(store.root),
        "deleted": True,
        "undo_entry_id": result["undo_entry_id"],
        "undo_state": result["undo_state"],
    }
    payload.update(summary)
    sync_warning = _kd_post_commit_sync(store)
    if sync_warning:
        payload["derived_sync_warning"] = sync_warning
    return payload, KD_EXIT_OK


# ---- undo：解析引擎 / H2 --discard-pending 预览 + --yes 同意门 ----


def cmd_undo(args):
    """`knowledgedock undo [--force | --discard-pending [--yes]]`。"""
    store = _kd_resolve_cli_store(args)
    force = bool(getattr(args, "force", False))
    discard = bool(getattr(args, "discard_pending", False))
    yes = bool(getattr(args, "yes", False))
    if force and discard:
        raise KdUsageError("--force 与 --discard-pending 互斥")
    if yes and not discard:
        raise KdUsageError("--yes 仅与 --discard-pending 同用")
    if discard:
        payload = kd_undo_discard_preview(store, yes=yes)
        if not yes:
            payload["status"] = "USAGE_ERROR"
            payload["hint"] = (
                "需要显式 --yes 才会放弃该 pending 条目；当前 0 磁盘变更"
            )
            return payload, KD_EXIT_USAGE_ERROR
        payload["status"] = "OK"
        return payload, KD_EXIT_OK
    payload = kd_undo_resolve(store, force=force)
    # 撤销还原工作区文件后同样做 fail-soft 派生同步（--discard-pending 不改工作区，不同步）
    sync_warning = _kd_post_commit_sync(store)
    if sync_warning:
        payload["derived_sync_warning"] = sync_warning
    return payload, KD_EXIT_OK


# ---- doctor：只读诊断（不受门控、0 写入） ----


def _kd_book_link_text(book: KdBook) -> str:
    chunks = [book.intro]
    for part_title, entries in book.parts:
        if part_title:
            chunks.append(part_title)
        for entry in entries:
            chunks.append(f"[[{entry.target_slug}]]")
            chunks.append(entry.display)
            chunks.append(entry.gloss)
    return "\n".join(chunks)


def _kd_scan_capture_entries(store: KdStore) -> list:
    """逐个 capture 文件返回 (dir_slug, capture_id, relpath, parsed|None)（fail-soft）。"""
    entries = []
    if not store.captures_dir.is_dir():
        return entries
    for slug_dir in sorted(store.captures_dir.iterdir()):
        if not slug_dir.is_dir():
            continue
        for path in sorted(slug_dir.glob("*.md")):
            capture_id = path.name[:-3]
            relpath = f"captures/{slug_dir.name}/{path.name}"
            parsed = None
            try:
                parsed = parse_capture_text(
                    path.read_bytes().decode("utf-8"), capture_id=capture_id
                )
            except (KdYamlError, KdInvalidInputError, UnicodeDecodeError, OSError):
                parsed = None
            entries.append((slug_dir.name, capture_id, relpath, parsed))
    return entries


def _kd_doctor_unbooked_clusters(docs, books) -> list:
    """只读建议 `unbooked_clusters`：总文档 >= 3 且含未入书文档的分类。

    入书成员按规范 slug + `legacy_slugs` 别名解析（与站点/书架同一别名规则：
    先规范 slug，再首个未被占用的 legacy 别名）。"""
    known = {doc.slug for doc in docs}
    aliases = {}
    for doc in docs:
        for alias in doc.legacy_slugs:
            if alias not in known and alias not in aliases:
                aliases[alias] = doc.slug
    booked = set()
    for book in books:
        for _part_title, entries in book.parts:
            for entry in entries:
                target = entry.target_slug
                if target in known:
                    booked.add(target)
                elif aliases.get(target) in known:
                    booked.add(aliases[target])
    by_category = {}
    for doc in docs:
        by_category.setdefault(doc.category, []).append(doc.slug)
    clusters = []
    for category in sorted(by_category):
        slugs = by_category[category]
        if len(slugs) < 3:
            continue
        unbooked = sorted(slug for slug in slugs if slug not in booked)
        if not unbooked:
            continue
        clusters.append(
            {
                "category": category,
                "total_docs": len(slugs),
                "unbooked_slugs": unbooked,
            }
        )
    return clusters


def cmd_doctor(args):
    """`knowledgedock doctor [--json]`：只读诊断（dangling_links / orphan_captures /
    degenerate_books / oversized_docs / invalid_files / interrupted_ops /
    sync_conflicts；另附只读建议 legacy_heading_markers / unbooked_clusters，
    不影响 `clean`；损坏/高版本 `categories.json` 计入 invalid_files）；
    不取变更锁、不受 INTERRUPTED_OP 门控、0 写入。"""
    store = _kd_resolve_cli_store(args)
    if getattr(args, "fix_rebind", False):
        return _kd_cmd_doctor_fix_rebind(store, args)
    docs, doc_invalid = scan_docs(store)
    books, book_invalid = scan_books(store)
    _captures, cap_invalid = scan_captures(store)
    capture_entries = _kd_scan_capture_entries(store)
    doc_slugs = {doc.slug for doc in docs}
    resolvable = _kd_doc_link_universe(store)

    dangling = []
    for doc in docs:
        for target in _kd_extract_wikilinks(doc.body):
            if target not in resolvable:
                dangling.append({"relpath": f"docs/{doc.slug}.md", "target": target})
    for book in books:
        for target in _kd_extract_wikilinks(_kd_book_link_text(book)):
            if target not in resolvable:
                dangling.append({"relpath": f"books/{book.book_id}.md", "target": target})
    for _dir_slug, _capture_id, relpath, parsed in capture_entries:
        if parsed is None:
            continue
        text = "\n".join([parsed.core, parsed.examples, parsed.confusion])
        for target in _kd_extract_wikilinks(text):
            if target not in resolvable:
                dangling.append({"relpath": relpath, "target": target})

    k_uid_map = {doc.k_uid: doc.slug for doc in docs}
    orphan_captures = []
    for dir_slug, capture_id, relpath, parsed in capture_entries:
        if parsed is None:
            continue
        if parsed.target_slug in doc_slugs:
            continue
        suggestion = k_uid_map.get(parsed.target_k_uid)
        if suggestion == parsed.target_slug:
            suggestion = None
        orphan_captures.append(
            {
                "relpath": relpath,
                "dir_slug": dir_slug,
                "capture_id": capture_id,
                "target_slug": parsed.target_slug,
                "target_k_uid": parsed.target_k_uid,
                "suggested_slug": suggestion,
            }
        )

    degenerate_books = []
    for book in books:
        chapters = sum(len(entries) for _part_title, entries in book.parts)
        if chapters <= 1:
            degenerate_books.append({"book_id": book.book_id, "chapters": chapters})

    oversized_docs = [
        {
            "slug": doc.slug,
            "relpath": f"docs/{doc.slug}.md",
            "body_chars": len(doc.body),
            "threshold": KD_DOCTOR_OVERSIZED_DOC_CHARS,
        }
        for doc in docs
        if len(doc.body) > KD_DOCTOR_OVERSIZED_DOC_CHARS
    ]

    legacy_heading_markers = []
    for doc in docs:
        headings = _kd_legacy_heading_markers(doc.body)
        if headings:
            legacy_heading_markers.append(
                {
                    "slug": doc.slug,
                    "relpath": f"docs/{doc.slug}.md",
                    "headings": headings,
                }
            )
    unbooked_clusters = _kd_doctor_unbooked_clusters(docs, books)

    _category_labels, category_invalid = kd_load_category_labels(store)
    category_invalid_files = (
        [KdInvalidFile(relpath=KD_CATEGORIES_JSON, reason=str(category_invalid))]
        if category_invalid is not None
        else []
    )
    invalid_files = [
        {"relpath": item.relpath, "reason": item.reason}
        for item in (
            *doc_invalid,
            *book_invalid,
            *cap_invalid,
            *category_invalid_files,
        )
    ]

    with FileLock(store.lock_path):
        interrupted_ops = kd_undo_interrupted_ops(store)

    sync_result = detect_coarse_mtime_content_changes(store)

    payload = {
        "schema_version": KD_SCHEMA_VERSION,
        "status": "OK",
        "store_root": str(store.root),
        "dangling_links": dangling,
        "orphan_captures": orphan_captures,
        "degenerate_books": degenerate_books,
        "oversized_docs": oversized_docs,
        "invalid_files": invalid_files,
        "legacy_heading_markers": legacy_heading_markers,
        "unbooked_clusters": unbooked_clusters,
        "interrupted_ops": interrupted_ops,
        "sync_conflicts": sync_result["changed"],
        "sync_conflicts_checked": sync_result["checked"],
        "sync_conflicts_unavailable": sync_result["unavailable"],
        "clean": not any(
            (
                dangling,
                orphan_captures,
                degenerate_books,
                oversized_docs,
                invalid_files,
                interrupted_ops,
                sync_result["changed"],
            )
        ),
    }
    return payload, KD_EXIT_OK
