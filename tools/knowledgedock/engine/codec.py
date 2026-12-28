# ===================== knowledgedock L2: YAML 子集与 Markdown 编解码（C2） =====================


class KdYamlError(KdInvalidInputError):
    """frontmatter / 正文无法按 knowledgedock 的 YAML 子集或结构约定解析（fail-soft 归类）。"""


# ---- slug / category 校验（C2 语法契约，违规定格 INVALID_INPUT） ----


def validate_slug(value) -> str:
    """`slug` / `book_id` 语法：`^[a-z0-9][a-z0-9-]{0,63}$`（fullmatch，禁止尾部
    换行等超出语法的尾缀）；违规抛 INVALID_INPUT。"""
    if not isinstance(value, str) or not KD_SLUG_RE.fullmatch(value):
        raise KdInvalidInputError(
            f"slug 违反语法 ^[a-z0-9][a-z0-9-]{{0,63}}$: {value!r}"
        )
    return value


def validate_category(value) -> str:
    """`category` 语法：`^[a-z0-9][a-z0-9-]{0,31}$`（fullmatch）；违规抛 INVALID_INPUT。"""
    if not isinstance(value, str) or not KD_CATEGORY_RE.fullmatch(value):
        raise KdInvalidInputError(
            f"category 违反语法 ^[a-z0-9][a-z0-9-]{{0,31}}$: {value!r}"
        )
    return value


# ---- 分类中文标签存储（C1）：<store_root>/categories.json v1 ----


def kd_validate_category_label(value) -> str:
    """分类中文标签校验：非空 str、`len(value.strip())` 在 1..64、禁换行与
    ASCII 控制字符（`< 0x20` 或 `0x7f`）；违规抛 INVALID_INPUT。"""
    if not isinstance(value, str):
        raise KdInvalidInputError(f"分类标签必须是字符串: {value!r}")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        raise KdInvalidInputError(f"分类标签不得包含换行或控制字符: {value!r}")
    stripped = value.strip()
    if not (1 <= len(stripped) <= KD_CATEGORY_LABEL_MAX_CHARS):
        raise KdInvalidInputError(
            f"分类标签去掉首尾空白后长度须在 1..{KD_CATEGORY_LABEL_MAX_CHARS}: "
            f"{value!r}"
        )
    return value


def kd_parse_categories_labels(text: str) -> dict:
    """严格解析 `categories.json` 文本 → `labels` 覆盖 dict（fail-closed）。

    顶层键必须恰为 `schema_version`（整数 1）与 `labels`（dict）；每个键须
    fullmatch `KD_CATEGORY_RE`；每个值须通过 `kd_validate_category_label`。
    `schema_version` 为整数但不等于 1 → SCHEMA_VERSION；JSON 语法损坏或 schema
    非法 → INVALID_INPUT。错误信息均指向 `knowledgedock doctor`。
    """
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise KdInvalidInputError(
            f"{KD_CATEGORIES_JSON} JSON 语法损坏（{exc}）；运行 knowledgedock doctor 查看诊断"
        )
    if not isinstance(data, dict):
        raise KdInvalidInputError(
            f"{KD_CATEGORIES_JSON} 顶层必须是 JSON 对象；运行 knowledgedock doctor 查看诊断"
        )
    version = data.get("schema_version")
    if isinstance(version, bool) or not isinstance(version, int):
        raise KdInvalidInputError(
            f"{KD_CATEGORIES_JSON} 缺少整数 schema_version；运行 knowledgedock doctor 查看诊断"
        )
    if version != KD_CATEGORIES_SCHEMA_VERSION:
        raise KdSchemaVersionError(
            f"{KD_CATEGORIES_JSON} schema_version={version} 不受支持"
            f"（仅支持 {KD_CATEGORIES_SCHEMA_VERSION}）；运行 knowledgedock doctor 查看诊断"
        )
    extra_keys = sorted(set(data) - {"schema_version", "labels"})
    if extra_keys:
        raise KdInvalidInputError(
            f"{KD_CATEGORIES_JSON} 含未知顶层键 {extra_keys}；运行 knowledgedock doctor 查看诊断"
        )
    labels_raw = data.get("labels")
    if not isinstance(labels_raw, dict):
        raise KdInvalidInputError(
            f"{KD_CATEGORIES_JSON} 缺少 labels 对象；运行 knowledgedock doctor 查看诊断"
        )
    labels = {}
    for key, value in labels_raw.items():
        if not isinstance(key, str) or not KD_CATEGORY_RE.fullmatch(key):
            raise KdInvalidInputError(
                f"{KD_CATEGORIES_JSON} 分类键违反语法"
                f" ^[a-z0-9][a-z0-9-]{{0,31}}$: {key!r}；运行 knowledgedock doctor 查看诊断"
            )
        try:
            kd_validate_category_label(value)
        except KdInvalidInputError as exc:
            raise KdInvalidInputError(
                f"{KD_CATEGORIES_JSON} 分类 {key!r} 的标签非法（{exc}）；"
                "运行 knowledgedock doctor 查看诊断"
            )
        labels[key] = value
    return {key: labels[key] for key in sorted(labels)}


def kd_render_categories_text(labels: dict) -> str:
    """渲染 `categories.json` v1（key 排序、2 空格缩进、尾换行）。"""
    payload = {
        "schema_version": KD_CATEGORIES_SCHEMA_VERSION,
        "labels": {key: labels[key] for key in sorted(labels)},
    }
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def kd_read_categories_snapshot(store: KdStore) -> "tuple[dict, object]":
    """单次读取并 fail-closed 解析 `categories.json` → `(labels 覆盖, live SHA|None)`。

    缺失 → `({}, None)`；同一批 bytes 同时用于解析校验与 SHA 计算（不存在
    「解析 A、另读哈希 B」的竞态窗口）。文件损坏 / schema 非法 → INVALID_INPUT；
    `schema_version != 1` → SCHEMA_VERSION。供 `knowledgedock category list/set/remove`
    共用（set/remove 在排他锁内 prepare 中调用并以该 SHA 作为变更 base）。
    """
    path = store.categories_path
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}, None
    except IsADirectoryError:
        raise KdInvalidInputError(
            f"{KD_CATEGORIES_JSON} 不是普通文件；运行 knowledgedock doctor 查看诊断: {path}"
        )
    except OSError as exc:
        raise KdInvalidInputError(
            f"{KD_CATEGORIES_JSON} 无法读取（{_reason(exc)}）；运行 knowledgedock doctor 查看诊断"
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise KdInvalidInputError(
            f"{KD_CATEGORIES_JSON} 不是合法 UTF-8（{exc}）；运行 knowledgedock doctor 查看诊断"
        )
    overrides = kd_parse_categories_labels(text)
    return overrides, hashlib.sha256(raw).hexdigest()


def kd_load_category_labels(store: KdStore) -> "tuple[dict, object]":
    """fail-soft 标签解析（渲染/只读路径）：返回 `(labels, invalid_reason)`。

    内置默认映射为底，合法 `categories.json` 的 `labels` 覆盖之；文件缺失视为
    合法空覆盖；损坏 / 高版本文件回退内置默认并返回原因（不抛异常）。
    """
    labels = dict(KD_DEFAULT_CATEGORY_LABELS)
    path = store.categories_path
    if not path.exists():
        return labels, None
    try:
        overrides, _live_sha = kd_read_categories_snapshot(store)
    except (KdError, OSError, UnicodeDecodeError) as exc:
        return labels, _reason(exc)
    labels.update(overrides)
    return labels, None


def kd_category_label(labels: dict, category) -> str:
    """在解析后的标签映射中查找分类中文名；未命中 / 空值回退原 slug。"""
    label = labels.get(category)
    if isinstance(label, str) and label:
        return label
    return str(category)


# ---- stdlib YAML 子集：标量 / flow 列表 ----

_DQ_ESCAPE_MAP = {'"': '"', "\\": "\\", "n": "\n", "t": "\t"}

_KEY_LINE_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*):(.*)$")
_BLOCK_ITEM_RE = re.compile(r"^[ \t]+-[ \t]?(.*)$")

_QUOTE_FIRST_CHARS = frozenset("'\"[]{}#&*!|>%@`")


def parse_scalar(text: str) -> str:
    """YAML 子集标量：plain / 'single' / "double"（支持 \\\\ \\\" \\n \\t 转义）。

    子集约定：单引号内不允许出现单引号（不支持 '' 转义）；双引号未知转义
    逐字保留反斜杠；plain 标量一律保持字符串（无 int/bool 推断）。
    """
    text = text.strip()
    if not text:
        return ""
    quote = text[0]
    if quote in "'\"":
        if len(text) < 2 or not text.endswith(quote):
            raise KdYamlError(f"引号标量未闭合: {text!r}")
        inner = text[1:-1]
        if quote == "'":
            if "'" in inner:
                raise KdYamlError(f"单引号标量内不允许单引号（子集）: {text!r}")
            return inner
        out = []
        i = 0
        while i < len(inner):
            ch = inner[i]
            if ch == "\\":
                if i + 1 >= len(inner):
                    raise KdYamlError(f"悬空反斜杠: {text!r}")
                nxt = inner[i + 1]
                if nxt in _DQ_ESCAPE_MAP:
                    out.append(_DQ_ESCAPE_MAP[nxt])
                    i += 2
                    continue
            out.append(ch)
            i += 1
        return "".join(out)
    return text


def parse_flow_list(text: str) -> list:
    """YAML 子集 flow 列表：`["a", 'b', c]` 或 `[]`；不支持嵌套。"""
    text = text.strip()
    if len(text) < 2 or not (text.startswith("[") and text.endswith("]")):
        raise KdYamlError(f"flow 列表需以 [ ] 包裹: {text!r}")
    inner = text[1:-1]
    items = []
    buf = ""
    quote = ""
    for ch in inner:
        if quote:
            buf += ch
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
            buf += ch
        elif ch == ",":
            items.append(buf)
            buf = ""
        else:
            buf += ch
    if quote:
        raise KdYamlError(f"flow 列表引号未闭合: {text!r}")
    if buf or items:
        items.append(buf)
    parsed = []
    for item in items:
        if not item.strip():
            raise KdYamlError(f"flow 列表含空元素: {text!r}")
        parsed.append(parse_scalar(item))
    if any("[" in item or "]" in item for item in parsed):
        raise KdYamlError(f"flow 列表不支持嵌套: {text!r}")
    return parsed


# ---- frontmatter：已知键结构化，未知键整块原样保留 ----


def split_frontmatter(text: str) -> "tuple[str, str]":
    """拆 `---` 围栏，返回 (frontmatter 文本, 围栏之后全部文本)。

    缺起始 / 缺结束围栏抛 KdYamlError（fail-soft 归类由扫描层完成）。
    """
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        raise KdYamlError("缺少 frontmatter 起始行 '---'")
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            return "\n".join(lines[1:idx]), "\n".join(lines[idx + 1:])
    raise KdYamlError("frontmatter 未闭合（缺少结束行 '---'）")


def parse_frontmatter(raw: str, known_keys, list_keys=()) -> "tuple[dict, list]":
    """解析 frontmatter：已知键结构化，未知键（如 aliases/cssclasses）整块
    原样保留（含其 block-list 续行），render 时字节级重发。

    list_keys 声明列表型已知键：空值且无 block 项时归一为 `[]`（而非 ""），
    避免合法的空 `tags:` / `legacy_slugs:` 被误判为不可解析。

    无法解析的行 / 已知键重复 / 值语法错误抛 KdYamlError。
    """
    fields = {}
    raw_blocks = []
    lines = raw.split("\n")
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        m = _KEY_LINE_RE.match(line)
        if m is None:
            raise KdYamlError(f"无法解析的 frontmatter 行: {line!r}")
        key = m.group(1)
        value = (m.group(2) or "").strip()
        if key in known_keys:
            if key in fields:
                raise KdYamlError(f"frontmatter 已知键重复: {key}")
            i += 1
            if value == "":
                items = []
                while i < n:
                    bm = _BLOCK_ITEM_RE.match(lines[i])
                    if bm is None:
                        break
                    items.append(parse_scalar(bm.group(1)))
                    i += 1
                if items:
                    fields[key] = items
                else:
                    fields[key] = [] if key in list_keys else ""
            elif value.startswith("["):
                fields[key] = parse_flow_list(value)
            else:
                fields[key] = parse_scalar(value)
        else:
            # 未知键：整块原样保留至下一个列 0 键行（或空行 / 结尾）
            block = [line]
            i += 1
            while i < n:
                nxt = lines[i]
                if not nxt.strip() or _KEY_LINE_RE.match(nxt):
                    break
                block.append(nxt)
                i += 1
            raw_blocks.append("\n".join(block))
    return fields, raw_blocks


def _needs_quoting(value: str) -> bool:
    """render 侧保守判定：出现 YAML 语义歧义字符即加双引号。"""
    if not value:
        return True
    if value != value.strip():
        return True
    if value[0] in _QUOTE_FIRST_CHARS:
        return True
    if value.startswith("- ") or value.startswith("? ") or value.startswith(": "):
        return True
    if ": " in value or " #" in value:
        return True
    if "\n" in value or "\t" in value:
        return True
    return False


def _render_double_quoted(value: str) -> str:
    out = []
    for ch in value:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\t":
            out.append("\\t")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def render_scalar(value: str) -> str:
    """标量渲染：安全 plain 原样，其余双引号转义（round-trip 稳定）。"""
    if _needs_quoting(value):
        return _render_double_quoted(value)
    return value


def render_flow_list(values) -> str:
    """列表渲染为 flow 风格 `["a", "b"]`。"""
    return "[" + ", ".join(render_scalar(v) for v in values) + "]"


def render_frontmatter(fields: dict, raw_blocks=()) -> str:
    """渲染 frontmatter：已知键按给定顺序（列表走 Obsidian block-list 风格），
    未知键 raw 块逐字节原样重发；结尾恒有换行。"""
    lines = []
    for key, value in fields.items():
        if isinstance(value, list):
            if not value:
                lines.append(f"{key}: []")
            else:
                lines.append(f"{key}:")
                for item in value:
                    lines.append(f"  - {render_scalar(item)}")
        else:
            lines.append(f"{key}: {render_scalar(value)}")
    for block in raw_blocks:
        lines.append(block)
    return "\n".join(lines) + "\n"


def _norm_body_after_marker(rest: str) -> str:
    """围栏后正文规范化：剥掉恰好一个前导换行（render 时补回）。"""
    if rest.startswith("\n"):
        return rest[1:]
    return rest


# ---- docs/<slug>.md 编解码 ----


@dataclass
class KdDoc:
    """知识文档：8 核心键 + 可选 legacy_slugs + 标准Markdown 正文。"""

    slug: str
    k_uid: str
    title: str
    category: str
    tags: list
    summary: str
    valid_for: str
    status: str
    updated_at: str
    legacy_slugs: list
    body: str
    raw_blocks: list


def parse_doc_text(text: str, slug=None) -> KdDoc:
    """解析 docs 文档文本；slug 给出时校验文件名语法。违规抛 KdYamlError /
    KdInvalidInputError（扫描层捕获后 fail-soft 归入 invalid_files）。"""
    fm_raw, rest = split_frontmatter(text)
    fields, raw_blocks = parse_frontmatter(
        fm_raw,
        KD_DOC_CORE_KEYS + KD_DOC_OPTIONAL_KEYS,
        list_keys=("tags",) + KD_DOC_OPTIONAL_KEYS,
    )
    if slug is not None:
        validate_slug(slug)
    missing = [key for key in KD_DOC_CORE_KEYS if key not in fields]
    if missing:
        raise KdYamlError(f"缺少核心键: {', '.join(missing)}")
    for key in ("k_uid", "title", "summary", "valid_for", "status", "updated_at", "category"):
        if not isinstance(fields[key], str):
            raise KdYamlError(f"{key} 必须是字符串标量")
    for key in ("k_uid", "title", "status", "updated_at"):
        if not fields[key].strip():
            raise KdYamlError(f"{key} 不得为空")
    validate_category(fields["category"])
    if fields["status"] not in (KD_STATUS_RAW, KD_STATUS_CURATED):
        raise KdYamlError(
            f"status 只允许 {KD_STATUS_RAW}/{KD_STATUS_CURATED}: {fields['status']!r}"
        )
    if not isinstance(fields["tags"], list):
        raise KdYamlError("tags 必须是列表")
    legacy = fields.get("legacy_slugs", [])
    if not isinstance(legacy, list):
        raise KdYamlError("legacy_slugs 必须是列表")
    for item in legacy:
        validate_slug(item)
    return KdDoc(
        slug=slug,
        k_uid=fields["k_uid"],
        title=fields["title"],
        category=fields["category"],
        tags=list(fields["tags"]),
        summary=fields["summary"],
        valid_for=fields["valid_for"],
        status=fields["status"],
        updated_at=fields["updated_at"],
        legacy_slugs=list(legacy),
        body=_norm_body_after_marker(rest),
        raw_blocks=raw_blocks,
    )


def render_doc_text(doc: KdDoc) -> str:
    """渲染 docs 文档文本（8 核心键 + 非空 legacy_slugs；raw 块原样重发）。"""
    fields = {
        "k_uid": doc.k_uid,
        "title": doc.title,
        "category": doc.category,
        "tags": doc.tags,
        "summary": doc.summary,
        "valid_for": doc.valid_for,
        "status": doc.status,
        "updated_at": doc.updated_at,
    }
    if doc.legacy_slugs:
        fields["legacy_slugs"] = doc.legacy_slugs
    head = "---\n" + render_frontmatter(fields, doc.raw_blocks) + "---\n"
    return head + ("\n" + doc.body if doc.body else "")


# ---- books/<book-id>.md 编解码 ----


@dataclass
class KdBookEntry:
    """阅读目录条目：`N. [[slug(#heading)(|display)]]( — gloss)`。"""

    target_slug: str
    heading: str
    display: str
    gloss: str


@dataclass
class KdBook:
    """书籍：5 核心键 + intro + `## 阅读目录`（可选 `### Part` 分段）。"""

    book_id: str
    title: str
    category: str
    summary: str
    updated_at: str
    intro: str
    parts: list
    raw_blocks: list


_ENTRY_RE = re.compile(r"^(\d+)\. \[\[([^|\]]+?)(?:\|([^\]]*))?\]\](?:\s*—\s*(.*))?$")


def _parse_book_entry(line: str) -> KdBookEntry:
    m = _ENTRY_RE.match(line)
    if m is None:
        raise KdYamlError(f"阅读目录条目无法解析: {line!r}")
    target = m.group(2)
    if "#" in target:
        slug, heading = target.split("#", 1)
    else:
        slug, heading = target, ""
    validate_slug(slug)
    return KdBookEntry(
        target_slug=slug,
        heading=heading,
        display=m.group(3) or "",
        gloss=m.group(4) or "",
    )


def _render_book_entry(ordinal: int, entry: KdBookEntry) -> str:
    inner = entry.target_slug
    if entry.heading:
        inner += f"#{entry.heading}"
    if entry.display:
        inner += f"|{entry.display}"
    line = f"{ordinal}. [[{inner}]]"
    if entry.gloss:
        line += f" — {entry.gloss}"
    return line


def parse_book_text(text: str, book_id=None) -> KdBook:
    """解析书籍文本；book_id 给出时校验文件名语法。违规抛 KdYamlError /
    KdInvalidInputError（fail-soft 归类由扫描层完成）。"""
    fm_raw, rest = split_frontmatter(text)
    fields, raw_blocks = parse_frontmatter(fm_raw, KD_BOOK_CORE_KEYS)
    if book_id is not None:
        validate_slug(book_id)
    missing = [key for key in KD_BOOK_CORE_KEYS if key not in fields]
    if missing:
        raise KdYamlError(f"缺少核心键: {', '.join(missing)}")
    for key in ("book_id", "title", "summary", "updated_at", "category"):
        if not isinstance(fields[key], str):
            raise KdYamlError(f"{key} 必须是字符串标量")
    for key in ("book_id", "title", "updated_at"):
        if not fields[key].strip():
            raise KdYamlError(f"{key} 不得为空")
    validate_category(fields["category"])
    lines = _norm_body_after_marker(rest).split("\n")
    toc_idx = None
    for idx, line in enumerate(lines):
        if line.strip() == KD_TOC_HEADING:
            toc_idx = idx
            break
    if toc_idx is None:
        raise KdYamlError(f"缺少 '{KD_TOC_HEADING}' 小节")
    intro = "\n".join(lines[:toc_idx]).rstrip("\n")
    parts = []
    part_title = None
    entries = []
    started = False
    for line in lines[toc_idx + 1:]:
        if not line.strip():
            continue
        if line.startswith(KD_BOOK_PART_HEADING_PREFIX):
            if started or entries:
                parts.append((part_title, entries))
            part_title = line[len(KD_BOOK_PART_HEADING_PREFIX):].strip()
            entries = []
            started = True
            continue
        entries.append(_parse_book_entry(line))
    parts.append((part_title, entries))
    return KdBook(
        book_id=book_id,
        title=fields["title"],
        category=fields["category"],
        summary=fields["summary"],
        updated_at=fields["updated_at"],
        intro=intro,
        parts=parts,
        raw_blocks=raw_blocks,
    )


def _render_book_body(book: KdBook) -> str:
    chunks = []
    if book.intro:
        chunks.append(book.intro)
    chunks.append(KD_TOC_HEADING)
    for part_title, entries in book.parts:
        if part_title is not None:
            chunks.append("")
            chunks.append(KD_BOOK_PART_HEADING_PREFIX + part_title)
        chunks.append("")
        for ordinal, entry in enumerate(entries, 1):
            chunks.append(_render_book_entry(ordinal, entry))
    return "\n".join(chunks) + "\n"


def render_book_text(book: KdBook) -> str:
    """渲染书籍文本（5 核心键 + intro + 阅读目录；条目按分段重新编号）。"""
    fields = {
        "book_id": book.book_id,
        "title": book.title,
        "category": book.category,
        "summary": book.summary,
        "updated_at": book.updated_at,
    }
    head = "---\n" + render_frontmatter(fields, book.raw_blocks) + "---\n"
    body = _render_book_body(book)
    return head + ("\n" + body if body else "")


# ---- captures/<slug>/<YYYYMMDD-HHMMSS>-<rand4>.md 编解码 ----


@dataclass
class KdCapture:
    """聊天捕获：4 YAML 键 + Core / Examples / Confusion 三小节。"""

    capture_id: str
    captured_at: str
    target_slug: str
    target_k_uid: str
    source_hint: str
    core: str
    examples: str
    confusion: str
    raw_blocks: list


_CAPTURE_SECTION_HEADINGS = ("Core", "Examples", "Confusion")
_CAPTURE_SECTION_LINES = frozenset(f"## {name}" for name in _CAPTURE_SECTION_HEADINGS)
_CAPTURE_SECTION_ORDER = list(_CAPTURE_SECTION_HEADINGS)


def validate_capture_id(stem) -> str:
    """capture 文件名干语法 `<YYYYMMDD-HHMMSS>-<rand4>`；违规抛 INVALID_INPUT。"""
    if not isinstance(stem, str) or not KD_CAPTURE_STEM_RE.fullmatch(stem):
        raise KdInvalidInputError(
            f"capture_id 违反语法 <YYYYMMDD-HHMMSS>-<rand4>: {stem!r}"
        )
    return stem


_FENCE_RUN_RE = re.compile(r"^(`{3,}|~{3,})")


def _capture_fence_open(line: str):
    """CommonMark 围栏子集的开启判定：<=3 空格缩进、行首 >=3 个连续的
    ` 或 ~（4+ 空格缩进是代码内容，非围栏）；backtick 围栏的 info string
    不得再含 backtick（` ```py x``` ` 一类是普通文本）。返回
    (fence_char, run_len)，非围栏行返回 None。"""
    body = line.lstrip(" ")
    if len(line) - len(body) >= 4:
        return None
    m = _FENCE_RUN_RE.match(body)
    if m is None:
        return None
    run = m.group(1)
    if run[0] == "`" and "`" in body[len(run):]:
        return None
    return run[0], len(run)


def _capture_fence_closer_run(line: str, fence_char: str) -> int:
    """CommonMark 围栏子集的关闭候选判定：返回该行作为 fence_char 围栏
    关闭行的 run 长度（<=3 空格缩进、去掉尾随空白后仅由该字符组成、
    重复 >= 3），非关闭行返回 0。"""
    body = line.lstrip(" ")
    if len(line) - len(body) >= 4:
        return 0
    body = body.rstrip(" \t")
    if len(body) < 3 or set(body) != {fence_char}:
        return 0
    return len(body)


def _split_capture_sections(body: str) -> dict:
    """按 `## Core / ## Examples / ## Confusion` 切正文；围栏内的同名行
    视为正文内容而非小节标题（fence-aware）。围栏按 CommonMark 子集判定
    （开启见 _capture_fence_open，关闭候选见 _capture_fence_closer_run），
    开启行与同字符、run 长度不小于开启 run 的首个独占行配对；未找到
    关闭行的开启行视为普通文本（unbalanced-tolerant：该行按正文处理，
    扫描从下一行继续，其后的小节标题与围栏仍然生效）；缺失或顺序不符
    抛错。"""
    lines = body.split("\n")
    # 每种围栏字符的关闭行候选（索引与 run 升序）+ 后缀最大 run：
    # O(1) 判定“此后不存在同字符足长关闭行”，配对扫描整体保持线性、
    # 不重扫已消费区间。
    cand_idx = {"`": [], "~": []}
    cand_run = {"`": [], "~": []}
    for idx, line in enumerate(lines):
        for ch in ("`", "~"):
            run = _capture_fence_closer_run(line, ch)
            if run:
                cand_idx[ch].append(idx)
                cand_run[ch].append(run)
    suf_max = {}
    for ch in ("`", "~"):
        suffix = [0] * (len(cand_run[ch]) + 1)
        for pos in range(len(cand_run[ch]) - 1, -1, -1):
            suffix[pos] = max(cand_run[ch][pos], suffix[pos + 1])
        suf_max[ch] = suffix
    ranges = []
    cursor = {"`": 0, "~": 0}
    i = 0
    n = len(lines)
    while i < n:
        opener = _capture_fence_open(lines[i])
        if opener is None:
            i += 1
            continue
        ch, run = opener
        idx_list = cand_idx[ch]
        run_list = cand_run[ch]
        pos = cursor[ch]
        while pos < len(idx_list) and idx_list[pos] <= i:
            pos += 1
        if pos >= len(idx_list) or suf_max[ch][pos] < run:
            cursor[ch] = pos
            i += 1  # 未闭合：开启行是普通文本，从下一行继续扫描
            continue
        while run_list[pos] < run:
            pos += 1
        ranges.append((i, idx_list[pos]))
        cursor[ch] = pos + 1
        i = idx_list[pos] + 1
    fenced = {i for lo, hi in ranges for i in range(lo, hi + 1)}
    found = []
    current = None
    buffers = {}
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if idx not in fenced and stripped in _CAPTURE_SECTION_LINES:
            name = stripped[3:]
            found.append(name)
            current = name
            buffers.setdefault(name, [])
            continue
        if current is not None:
            buffers[current].append(line)
    if found != _CAPTURE_SECTION_ORDER:
        raise KdYamlError(
            "capture 正文缺少 Core/Examples/Confusion 小节或顺序不符"
        )
    return {
        name: "\n".join(buffers.get(name, [])).strip("\n")
        for name in _CAPTURE_SECTION_ORDER
    }


def parse_capture_text(text: str, capture_id=None) -> KdCapture:
    """解析 capture 文本；capture_id 给出时校验文件名干语法。"""
    fm_raw, rest = split_frontmatter(text)
    fields, raw_blocks = parse_frontmatter(fm_raw, KD_CAPTURE_CORE_KEYS)
    if capture_id is not None:
        validate_capture_id(capture_id)
    missing = [key for key in KD_CAPTURE_CORE_KEYS if key not in fields]
    if missing:
        raise KdYamlError(f"缺少核心键: {', '.join(missing)}")
    for key in KD_CAPTURE_CORE_KEYS:
        if not isinstance(fields[key], str):
            raise KdYamlError(f"{key} 必须是字符串标量")
    for key in ("captured_at", "target_slug"):
        if not fields[key].strip():
            raise KdYamlError(f"{key} 不得为空")
    validate_slug(fields["target_slug"])
    sections = _split_capture_sections(_norm_body_after_marker(rest))
    return KdCapture(
        capture_id=capture_id,
        captured_at=fields["captured_at"],
        target_slug=fields["target_slug"],
        target_k_uid=fields["target_k_uid"],
        source_hint=fields["source_hint"],
        core=sections["Core"],
        examples=sections["Examples"],
        confusion=sections["Confusion"],
        raw_blocks=raw_blocks,
    )


def _render_capture_body(capture: KdCapture) -> str:
    chunks = []
    for name, content in (
        ("Core", capture.core),
        ("Examples", capture.examples),
        ("Confusion", capture.confusion),
    ):
        content = content.strip("\n")
        if content:
            chunks.append(f"## {name}\n\n{content}")
        else:
            chunks.append(f"## {name}")
    return "\n\n".join(chunks) + "\n"


def render_capture_text(capture: KdCapture) -> str:
    """渲染 capture 文本（4 核心键 + 三小节；raw 块原样重发）。"""
    fields = {
        "captured_at": capture.captured_at,
        "target_slug": capture.target_slug,
        "target_k_uid": capture.target_k_uid,
        "source_hint": capture.source_hint,
    }
    head = "---\n" + render_frontmatter(fields, capture.raw_blocks) + "---\n"
    return head + "\n" + _render_capture_body(capture)


# ---- 目录扫描：fail-soft 归档 invalid_files ----


@dataclass
class KdInvalidFile:
    """fail-soft 归档项：相对 store 根的路径 + 原因。"""

    relpath: str
    reason: str


def _reason(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}"


def scan_docs(store: KdStore):
    """扫描 docs/：返回 (docs, invalid_files)；文件名违反 slug 语法或
    frontmatter / 正文不可解析的文件跳过并归档。"""
    docs = []
    invalid = []
    if not store.docs_dir.is_dir():
        return docs, invalid
    for path in sorted(store.docs_dir.glob("*.md")):
        relpath = f"docs/{path.name}"
        try:
            slug = path.name[:-3]
            if not KD_SLUG_RE.fullmatch(slug):
                raise KdInvalidInputError(
                    f"文件名违反 slug 语法 ^[a-z0-9][a-z0-9-]{{0,63}}$: {path.name!r}"
                )
            docs.append(parse_doc_text(path.read_text(encoding="utf-8"), slug=slug))
        except (KdYamlError, KdInvalidInputError, UnicodeDecodeError, OSError) as exc:
            invalid.append(KdInvalidFile(relpath=relpath, reason=_reason(exc)))
    return docs, invalid


def scan_books(store: KdStore):
    """扫描 books/：返回 (books, invalid_files)（fail-soft 同 docs）。"""
    books = []
    invalid = []
    if not store.books_dir.is_dir():
        return books, invalid
    for path in sorted(store.books_dir.glob("*.md")):
        relpath = f"books/{path.name}"
        try:
            book_id = path.name[:-3]
            if not KD_SLUG_RE.fullmatch(book_id):
                raise KdInvalidInputError(
                    f"文件名违反 slug 语法 ^[a-z0-9][a-z0-9-]{{0,63}}$: {path.name!r}"
                )
            books.append(parse_book_text(path.read_text(encoding="utf-8"), book_id=book_id))
        except (KdYamlError, KdInvalidInputError, UnicodeDecodeError, OSError) as exc:
            invalid.append(KdInvalidFile(relpath=relpath, reason=_reason(exc)))
    return books, invalid


def scan_captures(store: KdStore):
    """扫描 captures/：返回 (captures, invalid_files)；目录名与文件名干
    均按语法校验，违规逐条 fail-soft 归档。"""
    captures = []
    invalid = []
    if not store.captures_dir.is_dir():
        return captures, invalid
    for slug_dir in sorted(store.captures_dir.iterdir()):
        if not slug_dir.is_dir():
            continue
        slug = slug_dir.name
        if not KD_SLUG_RE.fullmatch(slug):
            invalid.append(
                KdInvalidFile(
                    relpath=f"captures/{slug}",
                    reason=(
                        f"KdInvalidInputError: 目录名违反 slug 语法"
                        f" ^[a-z0-9][a-z0-9-]{{0,63}}$: {slug!r}"
                    ),
                )
            )
            continue
        for path in sorted(slug_dir.glob("*.md")):
            relpath = f"captures/{slug}/{path.name}"
            try:
                stem = path.name[:-3]
                if not KD_CAPTURE_STEM_RE.fullmatch(stem):
                    raise KdInvalidInputError(
                        "capture_id 违反语法 <YYYYMMDD-HHMMSS>-<rand4>: "
                        f"{path.name!r}"
                    )
                captures.append(
                    parse_capture_text(path.read_text(encoding="utf-8"), capture_id=stem)
                )
            except (KdYamlError, KdInvalidInputError, UnicodeDecodeError, OSError) as exc:
                invalid.append(KdInvalidFile(relpath=relpath, reason=_reason(exc)))
    return captures, invalid


def collect_invalid_files(store: KdStore) -> list:
    """聚合 docs/ + books/ + captures/ 的 fail-soft 归档项（knowledgedock doctor 的
    `invalid_files[]` 数据面；doctor 命令本身属后续里程碑）。"""
    _, doc_invalid = scan_docs(store)
    _, book_invalid = scan_books(store)
    _, capture_invalid = scan_captures(store)
    return [*doc_invalid, *book_invalid, *capture_invalid]


# ---- 2 态有效状态推导（C2） ----


def count_pending_captures(store: KdStore, slug: str) -> int:
    """`captures/<slug>/` 下的 capture 文件数（无论内容是否有效，在场即计）。"""
    slug_dir = store.captures_dir / slug
    if not slug_dir.is_dir():
        return 0
    return sum(1 for path in slug_dir.glob("*.md"))


def derive_effective_status(status: str, pending_captures: int) -> str:
    """有效状态：`status == raw` 或存在未消费 capture → `raw`，否则 `curated`。"""
    if status == KD_STATUS_RAW or pending_captures > 0:
        return KD_STATUS_RAW
    return KD_STATUS_CURATED
