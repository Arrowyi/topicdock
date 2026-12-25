# ===================== ed L2: YAML 子集与无损 Markdown 编解码（C2） =====================

_ED_SOURCE_VALUES = ("stated", "inferred")
_ED_ORIGIN_VALUES = ("user_direct", "confirmed", "migrated")
_ED_SENSITIVITY_VALUES = ("normal", "private")
_ED_ENTRY_STATUS_VALUES = ("active", "candidate", "needs_review")
_ED_ENTITY_STATUS_VALUES = ("active", "archived")
_ED_LESSON_DOMAIN_VALUES = ("engineering", "life", "collab")
_ED_LESSON_STATUS_VALUES = ("active", "candidate", "needs_review", "retired")

_ED_FRESHNESS_RE = re.compile(r"^review_after:([0-9]+)d$")

_ED_ENTITY_FRONTMATTER_ORDER = (
    "id",
    "kind",
    "status",
    "sensitivity",
    "title",
    "aliases",
    "scopes",
    "legacy_ids",
    "updated_at",
)
_ED_ENTITY_REQUIRED_KEYS = (
    "id",
    "kind",
    "status",
    "sensitivity",
    "title",
    "updated_at",
)
_ED_LESSON_FRONTMATTER_ORDER = (
    "id",
    "kind",
    "domain",
    "status",
    "source",
    "origin",
    "sensitivity",
    "freshness",
    "title",
    "aliases",
    "scopes",
    "entities",
    "verify_target",
    "from_topicdock",
    "see_knowledgedock",
    "valid_until",
    "updated_at",
)
_ED_LESSON_REQUIRED_KEYS = (
    "id",
    "kind",
    "domain",
    "status",
    "source",
    "origin",
    "sensitivity",
    "title",
    "updated_at",
)
_ED_FRESHNESS_ENGINEERING_DEFAULT = "review_after:180d"
_ED_FRESHNESS_OTHER_DEFAULT = "evergreen"


# ---- 标识符 / when / 枚举 / 日期值校验（C2） ----


def validate_doc_id(value) -> str:
    """`doc_id` 语法：`^[a-z0-9][a-z0-9-]{0,63}$`（fullmatch）；违规抛 INVALID_INPUT。"""
    if not isinstance(value, str) or not DOC_ID_RE.fullmatch(value):
        raise EdInvalidInputError(
            f"doc_id 违反语法 ^[a-z0-9][a-z0-9-]{{0,63}}$: {value!r}"
        )
    return value


def validate_key(value) -> str:
    """条目 `key` 语法：`^[a-z0-9][a-z0-9._-]{0,63}$`（fullmatch）；违规抛 INVALID_INPUT。"""
    if not isinstance(value, str) or not KEY_RE.fullmatch(value):
        raise EdInvalidInputError(
            f"key 违反语法 ^[a-z0-9][a-z0-9._-]{{0,63}}$: {value!r}"
        )
    return value


def normalize_when(value) -> str:
    """`when` 规范化：strip().lower()，连续空白归一为 `-`；空串 `""` 为默认。

    非空结果必须满足 WHEN_RE，否则抛 INVALID_INPUT。
    """
    if not isinstance(value, str):
        raise EdInvalidInputError(f"when 必须是字符串: {value!r}")
    normalized = re.sub(r"\s+", "-", value.strip().lower())
    if normalized == "":
        return ""
    if not WHEN_RE.fullmatch(normalized):
        raise EdInvalidInputError(f"when 违反语法 {WHEN_RE.pattern}: {value!r}")
    return normalized


def _ed_require_choice(value, allowed, label: str) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise EdInvalidInputError(f"{label} 只允许 {'/'.join(allowed)}: {value!r}")
    return value


def validate_freshness(value, label: str = "freshness") -> str:
    """`freshness` 只允许 `evergreen` 或 `review_after:Nd`。"""
    if value == "evergreen":
        return value
    if isinstance(value, str) and _ED_FRESHNESS_RE.fullmatch(value):
        return value
    raise EdInvalidInputError(
        f"{label} 只允许 evergreen 或 review_after:Nd: {value!r}"
    )


def default_freshness(domain: str) -> str:
    """缺省 freshness：engineering → review_after:180d；life/collab → evergreen。"""
    if domain == "engineering":
        return _ED_FRESHNESS_ENGINEERING_DEFAULT
    if domain in ("life", "collab"):
        return _ED_FRESHNESS_OTHER_DEFAULT
    raise EdInvalidInputError(
        f"domain 只允许 {'/'.join(_ED_LESSON_DOMAIN_VALUES)}: {domain!r}"
    )


def validate_valid_until(value, label: str = "valid_until") -> str:
    """`valid_until` 只允许 `YYYY-MM-DD` 或 `none`。"""
    if value == "none":
        return value
    return ed_validate_date(value, label)


def _ed_validate_str_list(value, label: str) -> list:
    if not isinstance(value, list):
        raise EdInvalidInputError(f"{label} 必须是列表: {value!r}")
    for item in value:
        if not isinstance(item, str):
            raise EdInvalidInputError(f"{label} 元素必须是字符串: {item!r}")
    return list(value)


def _ed_validate_title(value, label: str = "title") -> str:
    if not isinstance(value, str) or not value.strip():
        raise EdInvalidInputError(f"{label} 必须是非空字符串: {value!r}")
    return value


# ---- 条目 / 历史记录 / 文档 dataclass ----


@dataclass
class EdEntry:
    """实体文档内的一个活跃条目（身份 = `(key, when)`）。"""

    key: str
    updated_at: str
    when: str = ""
    source: str = "stated"
    origin: str = "user_direct"
    sensitivity: str = "normal"
    status: str = "active"
    freshness: str = "evergreen"
    valid_until: str = "none"
    body: str = ""


@dataclass
class EdHistoryRecord:
    """历史记录：被替代条目的完整头字段 + 演进原因 + 旧正文。"""

    key: str
    updated_at: str
    reason: str
    body: str = ""
    when: str = ""
    source: str = "stated"
    origin: str = "user_direct"
    sensitivity: str = "normal"
    status: str = "active"
    freshness: str = "evergreen"
    valid_until: str = "none"


@dataclass
class EdEntityDoc:
    """`entities/<id>.md`：frontmatter + `## Active` + `## History`。"""

    id: str
    title: str
    updated_at: str
    status: str = "active"
    sensitivity: str = "normal"
    aliases: list = field(default_factory=list)
    scopes: list = field(default_factory=list)
    legacy_ids: list = field(default_factory=list)
    active: list = field(default_factory=list)
    history: list = field(default_factory=list)


@dataclass
class EdLesson:
    """`lessons/<id>.md`：frontmatter + `## Applies When` + `## Lesson` (+ `## History`)。"""

    id: str
    title: str
    updated_at: str
    domain: str = "engineering"
    status: str = "active"
    source: str = "stated"
    origin: str = "user_direct"
    sensitivity: str = "normal"
    freshness: str = ""
    aliases: list = field(default_factory=list)
    scopes: list = field(default_factory=list)
    entities: list = field(default_factory=list)
    verify_target: str = ""
    from_topicdock: str = ""
    see_knowledgedock: str = ""
    valid_until: str = "none"
    applies_when: str = ""
    lesson: str = ""
    history: str = ""

    def __post_init__(self) -> None:
        # 仅声明的缺省表示 "" 才套用 domain 默认；None/False/0 等交由校验拒绝
        if self.freshness == "":
            self.freshness = default_freshness(self.domain)


def validate_entry(entry) -> EdEntry:
    """校验条目全字段并返回规范化副本（when 归一）。"""
    if not isinstance(entry, EdEntry):
        raise EdInvalidInputError(f"entry 必须是 EdEntry: {entry!r}")
    key = validate_key(entry.key)
    when = normalize_when(entry.when)
    source = _ed_require_choice(entry.source, _ED_SOURCE_VALUES, "entry.source")
    origin = _ed_require_choice(entry.origin, _ED_ORIGIN_VALUES, "entry.origin")
    sensitivity = _ed_require_choice(
        entry.sensitivity, _ED_SENSITIVITY_VALUES, "entry.sensitivity"
    )
    status = _ed_require_choice(entry.status, _ED_ENTRY_STATUS_VALUES, "entry.status")
    freshness = validate_freshness(entry.freshness, "entry.freshness")
    valid_until = validate_valid_until(entry.valid_until, "entry.valid_until")
    updated_at = ed_validate_date(entry.updated_at, "entry.updated_at")
    if not isinstance(entry.body, str):
        raise EdInvalidInputError(f"entry.body 必须是字符串: {entry.body!r}")
    return EdEntry(
        key=key,
        updated_at=updated_at,
        when=when,
        source=source,
        origin=origin,
        sensitivity=sensitivity,
        status=status,
        freshness=freshness,
        valid_until=valid_until,
        body=entry.body,
    )


def validate_history_record(record) -> EdHistoryRecord:
    """校验历史记录（头字段复用条目校验；reason 必须单行）。"""
    if not isinstance(record, EdHistoryRecord):
        raise EdInvalidInputError(f"history record 必须是 EdHistoryRecord: {record!r}")
    entry = validate_entry(
        EdEntry(
            key=record.key,
            updated_at=record.updated_at,
            when=record.when,
            source=record.source,
            origin=record.origin,
            sensitivity=record.sensitivity,
            status=record.status,
            freshness=record.freshness,
            valid_until=record.valid_until,
            body=record.body,
        )
    )
    if (
        not isinstance(record.reason, str)
        or "\n" in record.reason
        or "\r" in record.reason
    ):
        raise EdInvalidInputError(
            f"history.reason 必须是单行字符串: {record.reason!r}"
        )
    return EdHistoryRecord(
        key=entry.key,
        updated_at=entry.updated_at,
        reason=record.reason,
        body=entry.body,
        when=entry.when,
        source=entry.source,
        origin=entry.origin,
        sensitivity=entry.sensitivity,
        status=entry.status,
        freshness=entry.freshness,
        valid_until=entry.valid_until,
    )


def validate_entity_doc(doc) -> EdEntityDoc:
    """校验 entity 文档并返回规范化副本（含 (key, when) 活跃唯一性）。"""
    if not isinstance(doc, EdEntityDoc):
        raise EdInvalidInputError(f"entity doc 必须是 EdEntityDoc: {doc!r}")
    doc_id = validate_doc_id(doc.id)
    title = _ed_validate_title(doc.title)
    status = _ed_require_choice(doc.status, _ED_ENTITY_STATUS_VALUES, "entity.status")
    sensitivity = _ed_require_choice(
        doc.sensitivity, _ED_SENSITIVITY_VALUES, "entity.sensitivity"
    )
    aliases = _ed_validate_str_list(doc.aliases, "entity.aliases")
    scopes = _ed_validate_str_list(doc.scopes, "entity.scopes")
    legacy_ids = [
        validate_doc_id(item)
        for item in _ed_validate_str_list(doc.legacy_ids, "entity.legacy_ids")
    ]
    updated_at = ed_validate_date(doc.updated_at, "entity.updated_at")
    if not isinstance(doc.active, list):
        raise EdInvalidInputError("entity.active 必须是列表")
    active = [validate_entry(item) for item in doc.active]
    seen_pairs = set()
    for entry in active:
        pair = (entry.key, entry.when)
        if pair in seen_pairs:
            raise EdInvalidInputError(
                f"entity.active 存在重复 (key, when): {pair!r}"
            )
        seen_pairs.add(pair)
    if not isinstance(doc.history, list):
        raise EdInvalidInputError("entity.history 必须是列表")
    history = [validate_history_record(item) for item in doc.history]
    return EdEntityDoc(
        id=doc_id,
        title=title,
        updated_at=updated_at,
        status=status,
        sensitivity=sensitivity,
        aliases=aliases,
        scopes=scopes,
        legacy_ids=legacy_ids,
        active=active,
        history=history,
    )


def validate_lesson(lesson) -> EdLesson:
    """校验 lesson 文档并返回规范化副本（freshness 始终显式）。"""
    if not isinstance(lesson, EdLesson):
        raise EdInvalidInputError(f"lesson doc 必须是 EdLesson: {lesson!r}")
    doc_id = validate_doc_id(lesson.id)
    title = _ed_validate_title(lesson.title)
    domain = _ed_require_choice(lesson.domain, _ED_LESSON_DOMAIN_VALUES, "lesson.domain")
    status = _ed_require_choice(lesson.status, _ED_LESSON_STATUS_VALUES, "lesson.status")
    source = _ed_require_choice(lesson.source, _ED_SOURCE_VALUES, "lesson.source")
    origin = _ed_require_choice(lesson.origin, _ED_ORIGIN_VALUES, "lesson.origin")
    sensitivity = _ed_require_choice(
        lesson.sensitivity, _ED_SENSITIVITY_VALUES, "lesson.sensitivity"
    )
    if lesson.freshness == "":
        freshness = default_freshness(domain)
    else:
        freshness = validate_freshness(lesson.freshness, "lesson.freshness")
    aliases = _ed_validate_str_list(lesson.aliases, "lesson.aliases")
    scopes = _ed_validate_str_list(lesson.scopes, "lesson.scopes")
    entities = [
        validate_doc_id(item)
        for item in _ed_validate_str_list(lesson.entities, "lesson.entities")
    ]
    for field_name in (
        "verify_target",
        "from_topicdock",
        "see_knowledgedock",
        "applies_when",
        "lesson",
        "history",
    ):
        if not isinstance(getattr(lesson, field_name), str):
            raise EdInvalidInputError(f"lesson.{field_name} 必须是字符串")
    valid_until = validate_valid_until(lesson.valid_until, "lesson.valid_until")
    updated_at = ed_validate_date(lesson.updated_at, "lesson.updated_at")
    return EdLesson(
        id=doc_id,
        title=title,
        updated_at=updated_at,
        domain=domain,
        status=status,
        source=source,
        origin=origin,
        sensitivity=sensitivity,
        freshness=freshness,
        aliases=aliases,
        scopes=scopes,
        entities=entities,
        verify_target=lesson.verify_target,
        from_topicdock=lesson.from_topicdock,
        see_knowledgedock=lesson.see_knowledgedock,
        valid_until=valid_until,
        applies_when=lesson.applies_when,
        lesson=lesson.lesson,
        history=lesson.history,
    )


# ---- stdlib YAML 子集（flat 标量 + flat 字符串列表；mirror knowledgedock 20_codec 约定） ----

_ED_DQ_ESCAPE_MAP = {'"': '"', "\\": "\\", "n": "\n", "t": "\t", "r": "\r"}
_ED_KEY_LINE_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*):(.*)$")
_ED_BLOCK_ITEM_RE = re.compile(r"^[ \t]+-[ \t]?(.*)$")
_ED_QUOTE_FIRST_CHARS = frozenset("'\"[]{}#&*!|>%@`")


def _ed_scan_double_quoted(text: str, start: int):
    """从 `text[start] == '"'` 起扫描双引号标量，返回 `(value, end_exclusive)`。"""
    out = []
    i = start + 1
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == '"':
            return "".join(out), i + 1
        if ch == "\\":
            if i + 1 >= n:
                raise EdYamlError(f"悬空反斜杠: {text!r}")
            nxt = text[i + 1]
            if nxt in _ED_DQ_ESCAPE_MAP:
                out.append(_ED_DQ_ESCAPE_MAP[nxt])
            else:
                out.append("\\")
                out.append(nxt)
            i += 2
            continue
        out.append(ch)
        i += 1
    raise EdYamlError(f"引号标量未闭合: {text!r}")


def ed_parse_scalar(text: str) -> str:
    """YAML 子集标量：plain / 'single' / "double"（支持 \\\\ \\\" \\n \\t 转义）。"""
    text = text.strip()
    if not text:
        return ""
    quote = text[0]
    if quote in "'\"":
        if len(text) < 2 or not text.endswith(quote):
            raise EdYamlError(f"引号标量未闭合: {text!r}")
        if quote == "'":
            inner = text[1:-1]
            if "'" in inner:
                raise EdYamlError(f"单引号标量内不允许单引号（子集）: {text!r}")
            return inner
        value, end = _ed_scan_double_quoted(text, 0)
        if end != len(text):
            raise EdYamlError(f"双引号标量尾部有多余字符: {text!r}")
        return value
    return text


def ed_parse_flow_list(text: str) -> list:
    """YAML 子集 flow 列表：`["a", 'b', c]` 或 `[]`；不支持嵌套。

    扫描器与写出器（`ed_render_flow_list`）互逆：双引号内支持
    `\\\\ \\" \\n \\t` 转义且方括号/逗号合法；plain 元素不得含 `, [ ] " '`。
    """
    text = text.strip()
    if len(text) < 2 or not (text.startswith("[") and text.endswith("]")):
        raise EdYamlError(f"flow 列表需以 [ ] 包裹: {text!r}")
    inner = text[1:-1]
    parsed = []
    i = 0
    n = len(inner)
    expect_element = False
    while True:
        while i < n and inner[i].isspace():
            i += 1
        if i >= n:
            if expect_element:
                raise EdYamlError(f"flow 列表含空元素: {text!r}")
            break
        if inner[i] == ",":
            raise EdYamlError(f"flow 列表含空元素: {text!r}")
        if inner[i] == '"':
            value, i = _ed_scan_double_quoted(inner, i)
        elif inner[i] == "'":
            end = inner.find("'", i + 1)
            if end == -1:
                raise EdYamlError(f"引号标量未闭合: {text!r}")
            value = inner[i + 1:end]
            i = end + 1
        else:
            start = i
            while i < n and inner[i] != ",":
                if inner[i] in "[]\"'":
                    raise EdYamlError(f"flow 列表 plain 元素含非法字符: {text!r}")
                i += 1
            value = inner[start:i].strip()
            if value == "":
                raise EdYamlError(f"flow 列表含空元素: {text!r}")
        while i < n and inner[i].isspace():
            i += 1
        if i < n and inner[i] != ",":
            raise EdYamlError(f"flow 列表元素后缺少逗号: {text!r}")
        parsed.append(value)
        expect_element = False
        if i >= n:
            break
        i += 1  # 消费逗号
        expect_element = True
    return parsed


def ed_split_frontmatter(text: str) -> "tuple[str, str]":
    """拆 frontmatter 围栏，返回 (frontmatter 文本, 围栏之后全部文本)。"""
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        raise EdYamlError("缺少 frontmatter 起始行 '---'")
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            return "\n".join(lines[1:idx]), "\n".join(lines[idx + 1:])
    raise EdYamlError("frontmatter 未闭合（缺少结束行 '---'）")


def ed_parse_frontmatter(raw: str, known_keys, list_keys=()) -> dict:
    """严格解析 frontmatter：未知键 / 重复键 / 语法错误均抛 EdYamlError。"""
    known = set(known_keys)
    list_keys = set(list_keys)
    fields = {}
    lines = raw.split("\n")
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        m = _ED_KEY_LINE_RE.match(line)
        if m is None:
            raise EdYamlError(f"无法解析的 frontmatter 行: {line!r}")
        key = m.group(1)
        value = (m.group(2) or "").strip()
        if key not in known:
            raise EdYamlError(f"frontmatter 含未知键: {key}")
        if key in fields:
            raise EdYamlError(f"frontmatter 已知键重复: {key}")
        i += 1
        if value == "":
            items = []
            while i < n:
                bm = _ED_BLOCK_ITEM_RE.match(lines[i])
                if bm is None:
                    break
                items.append(ed_parse_scalar(bm.group(1)))
                i += 1
            if items:
                if key not in list_keys:
                    raise EdYamlError(f"标量键 {key} 不允许 block 列表")
                fields[key] = items
            else:
                fields[key] = [] if key in list_keys else ""
        elif value.startswith("["):
            if key not in list_keys:
                raise EdYamlError(f"标量键 {key} 不允许 flow 列表")
            fields[key] = ed_parse_flow_list(value)
        else:
            fields[key] = ed_parse_scalar(value)
    return fields


_ED_QUOTE_REQUIRED_CHARS = frozenset(',[]"\'#:\\')


def _ed_needs_quoting(value: str) -> bool:
    """写出侧保守判定：含影响 flow 列表扫描 / 标量语义的字符即加双引号。"""
    if not value:
        return True
    if value != value.strip():
        return True
    if any(ch in _ED_QUOTE_REQUIRED_CHARS for ch in value):
        return True
    if value[0] in _ED_QUOTE_FIRST_CHARS:
        return True
    if value.startswith("- ") or value.startswith("? ") or value.startswith(": "):
        return True
    if "\n" in value or "\t" in value or "\r" in value:
        return True
    return False


def _ed_render_double_quoted(value: str) -> str:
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
        elif ch == "\r":
            out.append("\\r")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def ed_render_scalar(value: str) -> str:
    if _ed_needs_quoting(value):
        return _ed_render_double_quoted(value)
    return value


def ed_render_flow_list(values) -> str:
    return "[" + ", ".join(ed_render_scalar(str(v)) for v in values) + "]"


def ed_render_frontmatter(fields: dict) -> str:
    lines = []
    for key, value in fields.items():
        if isinstance(value, list):
            lines.append(f"{key}: {ed_render_flow_list(value)}")
        else:
            lines.append(f"{key}: {ed_render_scalar(str(value))}")
    return "\n".join(lines) + "\n"


def _ed_norm_body_after_marker(rest: str) -> str:
    if rest.startswith("\n"):
        return rest[1:]
    return rest


# ---- 条目头 / 历史记录 / 2 空格缩进正文 ----


_ED_ENTRY_HEADER_RE = re.compile(
    r"^- \[([^\]]*)\] \(when=([^|]*) \| source=([^|]*) \| origin=([^|]*)"
    r" \| sensitivity=([^|]*) \| status=([^|]*) \| freshness=([^|]*)"
    r" \| valid_until=([^|]*) \| updated_at=([^|]*)\)$"
)


def render_entry_header(entry) -> str:
    validated = validate_entry(entry)
    return (
        f"- [{validated.key}] (when={validated.when} | source={validated.source}"
        f" | origin={validated.origin} | sensitivity={validated.sensitivity}"
        f" | status={validated.status} | freshness={validated.freshness}"
        f" | valid_until={validated.valid_until} | updated_at={validated.updated_at})"
    )


def _ed_render_history_header(record) -> str:
    validated = validate_history_record(record)
    return (
        f"- [{validated.key}] (when={validated.when} | source={validated.source}"
        f" | origin={validated.origin} | sensitivity={validated.sensitivity}"
        f" | status={validated.status} | freshness={validated.freshness}"
        f" | valid_until={validated.valid_until} | updated_at={validated.updated_at})"
    )


def _ed_parse_header_fields(line: str) -> dict:
    m = _ED_ENTRY_HEADER_RE.match(line)
    if m is None:
        raise EdYamlError(f"条目头行无法解析: {line!r}")
    return {
        "key": m.group(1),
        "when": m.group(2),
        "source": m.group(3),
        "origin": m.group(4),
        "sensitivity": m.group(5),
        "status": m.group(6),
        "freshness": m.group(7),
        "valid_until": m.group(8),
        "updated_at": m.group(9),
    }


def _ed_render_indented(text: str) -> list:
    """渲染正文续行：非空行前缀 2 空格，空行渲染为空行。"""
    if text == "":
        return []
    return ["" if line == "" else "  " + line for line in text.split("\n")]


def _ed_parse_indented_lines(lines, context: str) -> str:
    """解析正文续行：空行保留为空行，非空行必须恰以 2 空格前缀（剥 1 次）。"""
    out = []
    for line in lines:
        if line == "":
            out.append("")
        elif line.startswith("  "):
            out.append(line[2:])
        else:
            raise EdYamlError(f"{context} 正文续行必须以 2 个空格缩进: {line!r}")
    if not out:
        return ""
    return "\n".join(out)


def _ed_finish_entry(fields: dict, cont: list) -> EdEntry:
    body = _ed_parse_indented_lines(cont, "entry")
    return validate_entry(
        EdEntry(
            key=fields["key"],
            updated_at=fields["updated_at"],
            when=fields["when"],
            source=fields["source"],
            origin=fields["origin"],
            sensitivity=fields["sensitivity"],
            status=fields["status"],
            freshness=fields["freshness"],
            valid_until=fields["valid_until"],
            body=body,
        )
    )


def _ed_finish_history(fields: dict, cont: list) -> EdHistoryRecord:
    if not cont:
        raise EdYamlError("历史记录缺少 reason 行")
    first = cont[0]
    if not first.startswith("  reason:"):
        raise EdYamlError(f"历史记录首行必须是 '  reason: ...': {first!r}")
    remainder = first[len("  reason:"):]
    if remainder.startswith(" "):
        remainder = remainder[1:]
    body = _ed_parse_indented_lines(cont[1:], "history")
    record = EdHistoryRecord(
        key=fields["key"],
        updated_at=fields["updated_at"],
        reason=remainder,
        body=body,
        when=fields["when"],
        source=fields["source"],
        origin=fields["origin"],
        sensitivity=fields["sensitivity"],
        status=fields["status"],
        freshness=fields["freshness"],
        valid_until=fields["valid_until"],
    )
    return validate_history_record(record)


def _ed_split_sections(body_lines: list) -> list:
    """按列 0 的 `## ` 切节；缩进行永远属于当前节正文。"""
    sections = []
    current = None
    for line in body_lines:
        if line.startswith("## "):
            current = (line[3:].strip(), [])
            sections.append(current)
        elif current is None:
            if line.strip() == "":
                continue
            raise EdYamlError(f"正文首节之前出现非空行: {line!r}")
        else:
            current[1].append(line)
    return sections


def _ed_strip_final_newline(body: str) -> list:
    if body.endswith("\n"):
        body = body[:-1]
    return body.split("\n")


def _ed_parse_active_entries(lines: list) -> list:
    entries = []
    fields = None
    cont = []
    for line in lines:
        if line.startswith("- ["):
            if fields is not None:
                entries.append(_ed_finish_entry(fields, cont))
            fields = _ed_parse_header_fields(line)
            cont = []
        elif fields is None:
            if line.strip() == "":
                continue
            raise EdYamlError(f"Active 节条目之前出现非条目行: {line!r}")
        else:
            cont.append(line)
    if fields is not None:
        entries.append(_ed_finish_entry(fields, cont))
    seen = set()
    for entry in entries:
        pair = (entry.key, entry.when)
        if pair in seen:
            raise EdInvalidInputError(f"Active 节存在重复 (key, when): {pair!r}")
        seen.add(pair)
    return entries


def _ed_parse_history_records(lines: list) -> list:
    records = []
    fields = None
    cont = []
    for line in lines:
        if line.startswith("- ["):
            if fields is not None:
                records.append(_ed_finish_history(fields, cont))
            fields = _ed_parse_header_fields(line)
            cont = []
        elif fields is None:
            if line.strip() == "":
                continue
            raise EdYamlError(f"History 节记录之前出现非条目行: {line!r}")
        else:
            cont.append(line)
    if fields is not None:
        records.append(_ed_finish_history(fields, cont))
    return records


def _ed_parse_entity_body(body: str):
    if body.strip() == "":
        raise EdYamlError("entity 正文为空（缺少 ## Active 节）")
    sections = _ed_split_sections(_ed_strip_final_newline(body))
    if not sections:
        raise EdYamlError("entity 正文缺少 ## Active 节")
    mapping = {}
    for name, sec_lines in sections:
        if name not in ("Active", "History"):
            raise EdYamlError(f"entity 未知小节: ## {name}")
        if name in mapping:
            raise EdYamlError(f"entity 小节重复: ## {name}")
        mapping[name] = sec_lines
    if "Active" not in mapping:
        raise EdYamlError("entity 缺少 ## Active 节")
    active = _ed_parse_active_entries(mapping["Active"])
    history = _ed_parse_history_records(mapping.get("History", []))
    return active, history


def _ed_parse_lesson_body(body: str) -> dict:
    if body.strip() == "":
        raise EdYamlError("lesson 正文为空（缺少 ## Applies When / ## Lesson 节）")
    sections = _ed_split_sections(_ed_strip_final_newline(body))
    mapping = {}
    for name, sec_lines in sections:
        if name not in ("Applies When", "Lesson", "History"):
            raise EdYamlError(f"lesson 未知小节: ## {name}")
        if name in mapping:
            raise EdYamlError(f"lesson 小节重复: ## {name}")
        mapping[name] = _ed_parse_indented_lines(sec_lines, f"lesson ## {name}")
    for required in ("Applies When", "Lesson"):
        if required not in mapping:
            raise EdYamlError(f"lesson 缺少 ## {required} 节")
    return {
        "applies_when": mapping["Applies When"],
        "lesson": mapping["Lesson"],
        "history": mapping.get("History", ""),
    }


# ---- entities/<id>.md 编解码 ----


def parse_entity_text(text: str, doc_id=None) -> EdEntityDoc:
    """解析 entities 文档文本；doc_id 给出时校验文件名语法与 frontmatter 一致。"""
    fm_raw, rest = ed_split_frontmatter(text)
    fields = ed_parse_frontmatter(
        fm_raw,
        ("id", "kind", "status", "sensitivity", "title", "aliases", "scopes", "legacy_ids", "updated_at"),
        list_keys=("aliases", "scopes", "legacy_ids"),
    )
    if doc_id is not None:
        validate_doc_id(doc_id)
    missing = [key for key in _ED_ENTITY_REQUIRED_KEYS if key not in fields]
    if missing:
        raise EdYamlError(f"entity frontmatter 缺少核心键: {', '.join(missing)}")
    if fields["kind"] != "entity":
        raise EdYamlError(f"entity frontmatter kind 必须为 entity: {fields['kind']!r}")
    for scalar_key in ("id", "kind", "status", "sensitivity", "title", "updated_at"):
        if not isinstance(fields[scalar_key], str):
            raise EdYamlError(f"entity frontmatter {scalar_key} 必须是字符串标量")
    validate_doc_id(fields["id"])
    if doc_id is not None and fields["id"] != doc_id:
        raise EdYamlError(
            f"frontmatter id 与文件名不一致: {fields['id']!r} != {doc_id!r}"
        )
    for list_key in ("aliases", "scopes", "legacy_ids"):
        if list_key in fields and not isinstance(fields[list_key], list):
            raise EdYamlError(f"entity frontmatter {list_key} 必须是列表")
    active, history = _ed_parse_entity_body(_ed_norm_body_after_marker(rest))
    doc = EdEntityDoc(
        id=fields["id"],
        title=fields["title"],
        updated_at=fields["updated_at"],
        status=fields["status"],
        sensitivity=fields["sensitivity"],
        aliases=fields.get("aliases", []),
        scopes=fields.get("scopes", []),
        legacy_ids=fields.get("legacy_ids", []),
        active=active,
        history=history,
    )
    return validate_entity_doc(doc)


def render_entity_text(doc: EdEntityDoc) -> str:
    """渲染 entities 文档（列 0 节头 / 条目头 + 2 空格正文；字节稳定）。"""
    validated = validate_entity_doc(doc)
    fields = {
        "id": validated.id,
        "kind": "entity",
        "status": validated.status,
        "sensitivity": validated.sensitivity,
        "title": validated.title,
        "aliases": list(validated.aliases),
        "scopes": list(validated.scopes),
        "legacy_ids": list(validated.legacy_ids),
        "updated_at": validated.updated_at,
    }
    head = "---\n" + ed_render_frontmatter(fields) + "---\n"
    lines = ["## Active"]
    for entry in validated.active:
        lines.append(render_entry_header(entry))
        lines.extend(_ed_render_indented(entry.body))
    lines.append("## History")
    for record in validated.history:
        lines.append(_ed_render_history_header(record))
        lines.append("  reason: " + record.reason)
        lines.extend(_ed_render_indented(record.body))
    return head + "\n" + "\n".join(lines) + "\n"


# ---- lessons/<id>.md 编解码 ----


def parse_lesson_text(text: str, doc_id=None) -> EdLesson:
    """解析 lessons 文档文本；doc_id 给出时校验文件名语法与 frontmatter 一致。"""
    fm_raw, rest = ed_split_frontmatter(text)
    fields = ed_parse_frontmatter(
        fm_raw,
        _ED_LESSON_FRONTMATTER_ORDER,
        list_keys=("aliases", "scopes", "entities"),
    )
    if doc_id is not None:
        validate_doc_id(doc_id)
    missing = [key for key in _ED_LESSON_REQUIRED_KEYS if key not in fields]
    if missing:
        raise EdYamlError(f"lesson frontmatter 缺少核心键: {', '.join(missing)}")
    if fields["kind"] != "lesson":
        raise EdYamlError(f"lesson frontmatter kind 必须为 lesson: {fields['kind']!r}")
    for scalar_key in (
        "id",
        "kind",
        "domain",
        "status",
        "source",
        "origin",
        "sensitivity",
        "freshness",
        "title",
        "verify_target",
        "from_topicdock",
        "see_knowledgedock",
        "valid_until",
        "updated_at",
    ):
        if scalar_key in fields and not isinstance(fields[scalar_key], str):
            raise EdYamlError(f"lesson frontmatter {scalar_key} 必须是字符串标量")
    validate_doc_id(fields["id"])
    if doc_id is not None and fields["id"] != doc_id:
        raise EdYamlError(
            f"frontmatter id 与文件名不一致: {fields['id']!r} != {doc_id!r}"
        )
    domain = fields["domain"]
    _ed_require_choice(domain, _ED_LESSON_DOMAIN_VALUES, "lesson.domain")
    for list_key in ("aliases", "scopes", "entities"):
        if list_key in fields and not isinstance(fields[list_key], list):
            raise EdYamlError(f"lesson frontmatter {list_key} 必须是列表")
    freshness_raw = fields.get("freshness", "")
    if isinstance(freshness_raw, str) and freshness_raw == "":
        freshness = default_freshness(domain)
    else:
        freshness = validate_freshness(freshness_raw, "lesson.freshness")
    sections = _ed_parse_lesson_body(_ed_norm_body_after_marker(rest))
    lesson = EdLesson(
        id=fields["id"],
        title=fields["title"],
        updated_at=fields["updated_at"],
        domain=domain,
        status=fields["status"],
        source=fields["source"],
        origin=fields["origin"],
        sensitivity=fields["sensitivity"],
        freshness=freshness,
        aliases=fields.get("aliases", []),
        scopes=fields.get("scopes", []),
        entities=fields.get("entities", []),
        verify_target=fields.get("verify_target", ""),
        from_topicdock=fields.get("from_topicdock", ""),
        see_knowledgedock=fields.get("see_knowledgedock", ""),
        valid_until=fields.get("valid_until", "none") or "none",
        applies_when=sections["applies_when"],
        lesson=sections["lesson"],
        history=sections["history"],
    )
    return validate_lesson(lesson)


def render_lesson_text(lesson: EdLesson) -> str:
    """渲染 lessons 文档（freshness 恒显式写出；列 0 节头 + 2 空格正文）。"""
    validated = validate_lesson(lesson)
    fields = {
        "id": validated.id,
        "kind": "lesson",
        "domain": validated.domain,
        "status": validated.status,
        "source": validated.source,
        "origin": validated.origin,
        "sensitivity": validated.sensitivity,
        "freshness": validated.freshness,
        "title": validated.title,
        "aliases": list(validated.aliases),
        "scopes": list(validated.scopes),
        "entities": list(validated.entities),
        "verify_target": validated.verify_target,
        "from_topicdock": validated.from_topicdock,
        "see_knowledgedock": validated.see_knowledgedock,
        "valid_until": validated.valid_until,
        "updated_at": validated.updated_at,
    }
    head = "---\n" + ed_render_frontmatter(fields) + "---\n"
    lines = ["## Applies When"]
    lines.extend(_ed_render_indented(validated.applies_when))
    lines.append("## Lesson")
    lines.extend(_ed_render_indented(validated.lesson))
    if validated.history != "":
        lines.append("## History")
        lines.extend(_ed_render_indented(validated.history))
    return head + "\n" + "\n".join(lines) + "\n"


# ---- (key, when) 演进：替换 + 旧值沉入 ## History ----


def history_record_from_entry(entry, reason: str) -> EdHistoryRecord:
    """由被替代条目构造历史记录（保留旧 sensitivity / 正文 / 时间）。"""
    validated = validate_entry(entry)
    if not isinstance(reason, str) or "\n" in reason or "\r" in reason:
        raise EdInvalidInputError(f"history.reason 必须是单行字符串: {reason!r}")
    return validate_history_record(
        EdHistoryRecord(
            key=validated.key,
            updated_at=validated.updated_at,
            reason=reason,
            body=validated.body,
            when=validated.when,
            source=validated.source,
            origin=validated.origin,
            sensitivity=validated.sensitivity,
            status=validated.status,
            freshness=validated.freshness,
            valid_until=validated.valid_until,
        )
    )


def apply_entry_change(doc: EdEntityDoc, entry: EdEntry, reason: str) -> EdEntityDoc:
    """返回新 entity 文档：同 `(key, when)` 替换活跃条目并把旧值沉入 History。

    不同 `when` 的条目并存；原文档不被原地修改。`reason` 为非空单行演进原因。
    """
    validated_doc = validate_entity_doc(doc)
    new_entry = validate_entry(entry)
    if not isinstance(reason, str) or not reason.strip():
        raise EdInvalidInputError("演进原因 reason 必须是非空字符串")
    if "\n" in reason or "\r" in reason:
        raise EdInvalidInputError("演进原因 reason 必须是单行文本")
    active = list(validated_doc.active)
    history = list(validated_doc.history)
    for idx, existing in enumerate(active):
        if existing.key == new_entry.key and existing.when == new_entry.when:
            history.append(history_record_from_entry(existing, reason))
            active[idx] = new_entry
            return replace(validated_doc, active=active, history=history)
    active.append(new_entry)
    return replace(validated_doc, active=active, history=history)


# ---- 读视图：默认 + 条件条目的展示顺序与生效解析 ----


@dataclass
class EdActiveViewRow:
    """展示行：默认条目 marker 为 ""，条件条目为 `[when: <when>]`。"""

    key: str
    when: str
    marker: str
    entry: EdEntry


def build_active_view(doc: EdEntityDoc) -> list:
    """展示顺序：按 key 首次出现顺序分组；默认条目（when=""）在前，其后同 key
    条件条目按 when 升序，并附 `[when: <w>]` 标记。"""
    validated = validate_entity_doc(doc)
    key_order = []
    grouped = {}
    for entry in validated.active:
        if entry.key not in grouped:
            grouped[entry.key] = []
            key_order.append(entry.key)
        grouped[entry.key].append(entry)
    rows = []
    for key in key_order:
        entries = grouped[key]
        for entry in entries:
            if entry.when == "":
                rows.append(EdActiveViewRow(key=key, when="", marker="", entry=entry))
        conditionals = sorted(
            (e for e in entries if e.when != ""), key=lambda e: e.when
        )
        for entry in conditionals:
            rows.append(
                EdActiveViewRow(
                    key=key,
                    when=entry.when,
                    marker=f"[when: {entry.when}]",
                    entry=entry,
                )
            )
    return rows


def resolve_effective_entry(doc: EdEntityDoc, key, when="") -> "EdEntry | None":
    """查询生效条目：精确 `(key, when)` 命中优先；否则回退 `(key, "")` 默认条目。"""
    validated = validate_entity_doc(doc)
    target_key = validate_key(key)
    target_when = normalize_when(when)
    for entry in validated.active:
        if entry.key == target_key and entry.when == target_when:
            return entry
    if target_when != "":
        for entry in validated.active:
            if entry.key == target_key and entry.when == "":
                return entry
    return None


# ---- 文档文件 IO（store 已初始化才可读写；校验先于任何写盘） ----


def entity_doc_path(store: EdStore, doc_id) -> Path:
    return store.entities_dir / f"{validate_doc_id(doc_id)}.md"


def lesson_doc_path(store: EdStore, doc_id) -> Path:
    return store.lessons_dir / f"{validate_doc_id(doc_id)}.md"


def write_entity_doc(store: EdStore, doc: EdEntityDoc) -> Path:
    require_initialized(store)
    text = render_entity_text(doc)
    path = entity_doc_path(store, doc.id)
    atomic_write_text_unique(path, text)
    return path


def write_lesson_doc(store: EdStore, lesson: EdLesson) -> Path:
    require_initialized(store)
    text = render_lesson_text(lesson)
    path = lesson_doc_path(store, lesson.id)
    atomic_write_text_unique(path, text)
    return path


def read_entity_doc(store: EdStore, doc_id) -> EdEntityDoc:
    require_initialized(store)
    path = entity_doc_path(store, doc_id)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise EdNotFoundError(f"entity 文档不存在: {path}")
    except (OSError, UnicodeDecodeError) as exc:
        raise EdInvalidInputError(f"无法读取 entity 文档 {path}: {exc}")
    return parse_entity_text(text, doc_id=doc_id)


def read_lesson_doc(store: EdStore, doc_id) -> EdLesson:
    require_initialized(store)
    path = lesson_doc_path(store, doc_id)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise EdNotFoundError(f"lesson 文档不存在: {path}")
    except (OSError, UnicodeDecodeError) as exc:
        raise EdInvalidInputError(f"无法读取 lesson 文档 {path}: {exc}")
    return parse_lesson_text(text, doc_id=doc_id)
