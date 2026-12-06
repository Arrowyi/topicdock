# ===================== L2: MarkdownCodec =====================

SUPPORTED_SCHEMA_VERSION = 1

_TRACKS = ("C", "R", "Q", "A")

_HOP_HEADER_PREFIX = "<!-- topicdock-hop: "
_HOP_HEADER_SUFFIX = " -->"
_HOP_HEADER_REQUIRED = (
    "v", "hop_id", "topic_origin", "title", "parents",
    "session_id", "created_at", "actor", "summary", "next_focus", "artifacts",
)

_ITEM_SEPARATORS = (
    " — 依据(verified): ",
    " — 依据(inferred): ",
    " — 原因: ",
    " — 断点: ",
)

_HOP_FIELD_ORDER = (
    "结论正文", "一句话依据", "一句话原因", "推导与权衡",
    "核心证据 (verified)", "核心证据 (inferred)", "重审条件", "断点",
)

_CQ_HEADINGS = (
    ("C", "### 核心背景与已拍板结论 (Confirmed `[C]`)"),
    ("R", "### 已排除方案与被推翻结论 (Rejected & Overturned `[R]`)"),
    ("Q", "### 待继续讨论与未决问题 (Open Questions `[Q]`)"),
)

_A_LINE_RE = re.compile(r"^- \[([x~ ])\] \[([A-Za-z0-9-]+):([CRQA]\d+)\] (.*)$")
_PLAIN_LINE_RE = re.compile(r"^- \[([A-Za-z0-9-]+):([CRQA]\d+)\] (.*)$")
_TRAILING_TAG_RE = re.compile(r"^(.*) \(([^()]*)\)$", re.DOTALL)
_HOP_BLOCK_RE = re.compile(r"^### \[([A-Za-z0-9_]+)\] \((.*)\)$")
_LATEST_HEAD_RE = re.compile(
    r"^- \*\*(\S+)\*\* \(`([^`]*)` \| actor: `([^`]*)`"
    r" \| parents: `([^`]*)` \| sha: `([^`]*)`\)$"
)


class UnsupportedSchemaVersion(Exception):
    """账本/hop 的 schema_version 高于本引擎支持的版本。"""


# ---------- 数据结构 ----------

@dataclass
class TopicItem:
    item_id: str                       # 'C1'/'R1'/'Q1'/'A2'（不含 topic 前缀）
    track: str                         # 'C'|'R'|'Q'|'A'
    statement: str = ""                # 单行化正文
    a_state: str | None = None         # 'x'|'~'|' '，仅 A 轨
    evidence_status: str | None = None  # 'verified'|'inferred'
    basis: str | None = None           # 依据/原因/断点正文
    rationale: str = ""                # 推导与权衡（hop 块富字段）
    evidence_detail: str = ""          # 核心证据（hop 块富字段）
    review_cond: str = ""              # 重审条件（hop 块富字段）
    trace_records: list[str] = field(default_factory=list)


@dataclass
class LatestHop:
    hop_id: str = ""
    updated_at: str = ""
    actor: str = ""
    parents: list[str] = field(default_factory=list)
    sha12: str = ""
    summary: str = ""
    next_focus: str = ""


@dataclass
class TopicDoc:
    schema_version: int = SUPPORTED_SCHEMA_VERSION
    topic_id: str = ""
    title: str = ""
    head_hop: str = ""
    updated_at: str = ""
    last_actor: str = ""
    next_seq: dict[str, int] = field(default_factory=dict)
    items: dict[str, list[TopicItem]] = field(
        default_factory=lambda: {track: [] for track in _TRACKS}
    )
    artifacts: list[tuple[str, str, str | None]] = field(default_factory=list)
    latest: LatestHop | None = None


@dataclass
class HopBlock:
    item_id: str
    op: str                            # create|update|overturn|resolve|fold|inherit|retract
    status: str | None = None          # 'verified'|'inferred'
    a_state: str | None = None         # 'x'|'~'|' '
    from_items: list[str] = field(default_factory=list)
    origin: str | None = None          # '<topic>:<item>@<hop>'
    fields: dict[str, str] = field(default_factory=dict)  # 操作后完整条目快照


@dataclass
class HopDoc:
    header: dict = field(default_factory=dict)
    blocks: list[HopBlock] = field(default_factory=list)


@dataclass
class ApplyContext:
    hop_id: str = ""
    new_seq: dict[str, int] = field(default_factory=dict)


# ---------- 条目文本转义 ----------

def _flatten_item_text(text: str) -> str:
    """条目文本压平为单行：内部换行替换为空格（design §4.2(1)）。"""
    return str(text).replace("\n", " ").replace("\r", " ")


def _escape_trailing_tag_group(text: str) -> str:
    """行尾 `(…)` 组转义为 `&#40;…)`，避免解析端误认作行尾短标（现行批准口径）。"""
    match = _TRAILING_TAG_RE.match(text)
    if match:
        return match.group(1) + " &#40;" + match.group(2) + ")"
    return text


def _structural_separator(item: TopicItem) -> str | None:
    """按渲染形态返回结构分隔符；Q 轨与 C-无-status 的 basis 不渲染 → None。"""
    if not item.basis:
        return None
    if item.track == "C" and item.evidence_status:
        return f" — 依据({item.evidence_status}): "
    if item.track == "R":
        return " — 原因: "
    if item.track == "A":
        return " — 断点: "
    return None


def _minimal_separator_escape(body: str, boundary: int | None) -> str:
    """合成体级语义最小转义：仅转义会造成 parse 错分的完整分隔符模式出现处。

    boundary = 结构分隔符起始索引（无结构分隔符 → None）。存在结构分隔符时只转义
    起始索引大于 boundary 的模式：结构分隔符本体保留（rfind 命中真实边界），
    statement 内更早的模式因 rfind 取最右边界而无害；无结构分隔符时转义全部出现处
    （只转义最后一个会让更早的明文模式赢 rfind）。转义只作用于模式内 U+2014 本体；
    判定与修复均为确定性纯函数，且只依赖合成体内分隔符位置（不经 unescape 判等）。
    """
    em_dash_positions: set[int] = set()
    for sep in _ITEM_SEPARATORS:
        start = body.find(sep)
        while start != -1:
            if boundary is None or start > boundary:
                em_dash_positions.add(start + 1)
            start = body.find(sep, start + 1)
    if not em_dash_positions:
        return body
    return "".join(
        "&#8212;" if index in em_dash_positions else char
        for index, char in enumerate(body)
    )


def unescape_item_text(text: str) -> str:
    """条目文本解码正典：`&#8212;`→`—`、`&#40;`→`(`（幂等）。

    L3 `refresh_match_index` 以此为 FTS 喂词正典形（增量/重建/迁移三路统一）。
    """
    return text.replace("&#8212;", "—").replace("&#40;", "(")


def _split_item_body(body: str) -> tuple[str, str | None, str | None, str | None]:
    """拆解条目行剩余部分 → (statement, evidence_status, basis, trace_tag)。"""
    tag = None
    match = _TRAILING_TAG_RE.match(body)
    if match and match.group(2):
        tag = match.group(2)
        body = match.group(1)
    statement, status, basis = body, None, None
    best_index, best_sep = -1, None
    for sep in _ITEM_SEPARATORS:
        index = body.rfind(sep)
        if index > best_index:
            best_index, best_sep = index, sep
    if best_sep is not None:
        statement = body[:best_index]
        basis = body[best_index + len(best_sep):]
        if best_sep.startswith(" — 依据("):
            status = "verified" if "verified" in best_sep else "inferred"
    return (
        unescape_item_text(statement),
        status,
        unescape_item_text(basis) if basis is not None else None,
        tag,
    )


def _tag_to_records(tag: str | None) -> list[str]:
    """简单跳号短标 (H001→H002) 还原为 records；折叠/R 形态返回 []。"""
    if not tag:
        return []
    parts = tag.split("→")
    if parts and all(re.fullmatch(r"H\d+", part) for part in parts):
        return parts
    return []


# ---------- 行尾短标（D-P4/D-P30） ----------

def _tag_fits(tag: str) -> bool:
    return len(tag) <= 20 and len(tag.encode("utf-8")) <= 32


def _truncate_tag(tag: str) -> str:
    return tag[:18] + ")" if len(tag) > 20 else tag


def format_trace_tag(
    records: list[str],
    origin_hop: str | None = None,
    overturn_hop: str | None = None,
) -> str:
    """生成 ≤20 字符 / UTF-8 ≤32B 的行尾短标，全形态带确定性降级链。"""
    if origin_hop is not None and overturn_hop is not None:
        tag = f"(原立{origin_hop}→推翻{overturn_hop})"
        if _tag_fits(tag):
            return tag
        tag = f"(推翻{overturn_hop})"
        if _tag_fits(tag):
            return tag
        return _truncate_tag(tag)
    hops = [record for record in records if record]
    if not hops:
        return ""
    first, last, count = hops[0], hops[-1], len(hops)
    if count == 1:
        tag = f"({first})"
    elif count <= 3:
        tag = "(" + "→".join(hops) + ")"
    else:
        tag = f"({first}→..→{last}, {count}跳)"
    if _tag_fits(tag):
        return tag
    if count > 3:
        tag = f"({first}..+{count}跳)"
        if _tag_fits(tag):
            return tag
    tag = f"({first})"
    if _tag_fits(tag):
        return tag
    return _truncate_tag(tag)


# ---------- topics/<id>.md ----------

def _render_item_line(doc: TopicDoc, item: TopicItem, tag: str | None) -> str:
    # 压平为单行；行尾 `(…)` 组按现行口径转义（design §4.2(1)）
    statement = _escape_trailing_tag_group(_flatten_item_text(item.statement))
    sep = _structural_separator(item)
    if sep is None:
        # 合成体无结构分隔符（Q 轨 / C-无-status / 无 basis）→ 全部模式出现处最小转义
        body = _minimal_separator_escape(statement, None)
    else:
        basis = _escape_trailing_tag_group(_flatten_item_text(item.basis))
        body = _minimal_separator_escape(statement + sep + basis, len(statement))
    if tag:
        body += f" {tag}"
    prefix = f"[{doc.topic_id}:{item.item_id}]"
    if item.track == "A":
        state = item.a_state if item.a_state is not None else " "
        return f"- [{state}] {prefix} {body}"
    return f"- {prefix} {body}"


def _parse_item_line(line: str, is_action: bool) -> TopicItem | None:
    topic_id, item_id, body, a_state = None, None, None, None
    if is_action:
        match = _A_LINE_RE.match(line)
        if match is None:
            return None
        a_state, topic_id, item_id, body = match.groups()
    else:
        match = _PLAIN_LINE_RE.match(line)
        if match is None:
            return None
        topic_id, item_id, body = match.groups()
    statement, status, basis, tag = _split_item_body(body)
    track = item_id[:1]
    return TopicItem(
        item_id=item_id,
        track=track,
        statement=statement,
        a_state=a_state if track == "A" else None,
        evidence_status=status,
        basis=basis,
        trace_records=_tag_to_records(tag),
    )


def parse_topic_md(text: str) -> TopicDoc:
    """解析 topics/<id>.md；schema_version > 1 抛 UnsupportedSchemaVersion。"""
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        raise ValueError("topics md 必须以 --- frontmatter 开始")
    frontmatter_end = None
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            frontmatter_end = index
            break
    if frontmatter_end is None:
        raise ValueError("frontmatter 未闭合")
    raw: dict[str, str] = {}
    for line in lines[1:frontmatter_end]:
        if not line.strip():
            continue
        key, _, value = line.partition(": ")
        raw[key.strip()] = value.strip()

    try:
        schema_version = int(raw.get("schema_version", str(SUPPORTED_SCHEMA_VERSION)))
    except ValueError:
        schema_version = SUPPORTED_SCHEMA_VERSION
    if schema_version > SUPPORTED_SCHEMA_VERSION:
        raise UnsupportedSchemaVersion(
            f"schema_version {schema_version} > {SUPPORTED_SCHEMA_VERSION}"
        )

    title_raw = raw.get("title", "")
    title = title_raw
    if title_raw.startswith('"'):
        try:
            title = json.loads(title_raw)
        except ValueError:
            title = title_raw

    try:
        next_seq = json.loads(raw.get("next_seq", "{}"))
    except ValueError:
        next_seq = {}
    if not isinstance(next_seq, dict):
        next_seq = {}

    doc = TopicDoc(
        schema_version=schema_version,
        topic_id=raw.get("topic_id", ""),
        title=title,
        head_hop=raw.get("head_hop", ""),
        updated_at=raw.get("updated_at", ""),
        last_actor=raw.get("last_actor", ""),
        next_seq=next_seq,
    )

    section = None
    subtrack = None
    for line in lines[frontmatter_end + 1:]:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("## 1."):
            section, subtrack = "crq", None
            continue
        if stripped.startswith("## 2."):
            section, subtrack = "A", None
            continue
        if stripped.startswith("## 3."):
            section, subtrack = "artifacts", None
            continue
        if stripped.startswith("## 4."):
            section, subtrack = "latest", None
            continue
        if stripped.startswith("### ") and section == "crq":
            for track, heading in _CQ_HEADINGS:
                if stripped == heading or stripped.startswith(heading.rstrip("`]") + "`]"):
                    subtrack = track
                    break
            else:
                subtrack = None
            continue
        if not stripped.startswith("- "):
            continue
        content = stripped[2:]
        if section == "crq" and subtrack:
            item = _parse_item_line(stripped, is_action=False)
            if item is not None:
                doc.items[subtrack].append(item)
        elif section == "A":
            item = _parse_item_line(stripped, is_action=True)
            if item is not None:
                doc.items["A"].append(item)
        elif section == "artifacts":
            name, _, rest = content.partition(": ")
            if not name or not rest:
                continue
            path, sep, note = rest.partition(" — ")
            doc.artifacts.append((name, path, note if sep else None))
        elif section == "latest":
            head = _LATEST_HEAD_RE.match(stripped)
            if head:
                hop_id, updated_at, actor, parents_raw, sha12 = head.groups()
                doc.latest = LatestHop(
                    hop_id=hop_id,
                    updated_at=updated_at,
                    actor=actor,
                    parents=[p for p in parents_raw.split("+") if p],
                    sha12=sha12,
                )
            elif content.startswith("本跳摘要: "):
                if doc.latest is not None:
                    doc.latest.summary = content[len("本跳摘要: "):]
            elif content.startswith("待续焦点 (Next Focus): "):
                if doc.latest is not None:
                    doc.latest.next_focus = content[len("待续焦点 (Next Focus): "):]
    return doc


def render_topic_md(doc: TopicDoc, trace_tags: dict[str, str]) -> str:
    out = [
        "---",
        f"schema_version: {doc.schema_version}",
        f"topic_id: {doc.topic_id}",
        f"title: {json.dumps(doc.title, ensure_ascii=False)}",
        f"head_hop: {doc.head_hop}",
        f"updated_at: {doc.updated_at}",
        f"last_actor: {doc.last_actor}",
        "next_seq: " + json.dumps(doc.next_seq, ensure_ascii=False, separators=(", ", ": ")),
        "---",
        "",
        "## 1. 认知与定论 (Knowledge & Conclusions)",
        "",
    ]
    for track, heading in _CQ_HEADINGS:
        out.append(heading)
        for item in doc.items.get(track, []):
            out.append(_render_item_line(doc, item, trace_tags.get(item.item_id)))
        out.append("")
    out.append("## 2. 行动与进展 (Session Actions `[A]`)")
    for item in doc.items.get("A", []):
        out.append(_render_item_line(doc, item, trace_tags.get(item.item_id)))
    out.append("")
    out.append("## 3. 关联文件链接")
    for name, path, note in doc.artifacts:
        out.append(f"- {name}: {path} — {note}" if note else f"- {name}: {path}")
    out.append("")
    out.append("## 4. 最新一跳 (Latest Hop)")
    if doc.latest is not None:
        latest = doc.latest
        out.append(
            f"- **{latest.hop_id}** (`{latest.updated_at}` | actor: `{latest.actor}`"
            f" | parents: `{'+'.join(latest.parents)}` | sha: `{latest.sha12}`)"
        )
        out.append(f"- 本跳摘要: {latest.summary}")
        out.append(f"- 待续焦点 (Next Focus): {latest.next_focus}")
    out.append("")
    return "\n".join(out)


# ---------- hops/hop-NNN.md ----------

def _canonical_hop_json(header: dict) -> str:
    for key in _HOP_HEADER_REQUIRED:
        if key not in header:
            raise ValueError(f"hop 头缺少必填字段: {key}")
    text = json.dumps(header, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    text = text.replace("--", "-\\u002d").replace("<", "\\u003c").replace(">", "\\u003e")
    return text


def _render_block_title(block: HopBlock) -> str:
    attrs = [f"op={block.op}"]
    if block.status:
        attrs.append(f"status={block.status}")
    if block.a_state is not None:
        attrs.append(f"state={'space' if block.a_state == ' ' else block.a_state}")
    if block.from_items:
        attrs.append(f"from={'+'.join(block.from_items)}")
    if block.origin:
        attrs.append(f"origin={block.origin}")
    return f"### [{block.item_id}] ({', '.join(attrs)})"


def _render_field_lines(name: str, value: str) -> list[str]:
    raw_lines = str(value).split("\n")
    out = [f"- {name}: {raw_lines[0]}"]
    for line in raw_lines[1:]:
        if line.startswith("### ["):
            line = "\\### [" + line[len("### ["):]
        out.append("  " + line)
    return out


def render_hop_md(hop: HopDoc) -> str:
    header = hop.header
    out = [
        f"{_HOP_HEADER_PREFIX}{_canonical_hop_json(header)}{_HOP_HEADER_SUFFIX}",
        "",
        f"# Hop {header['hop_id']} — {header['topic_origin']}",
    ]
    for block in hop.blocks:
        out.append("")
        out.append(_render_block_title(block))
        for name in _HOP_FIELD_ORDER:
            if name in block.fields:
                out.extend(_render_field_lines(name, block.fields[name]))
    return "\n".join(out) + "\n"


def _parse_block_title(line: str) -> HopBlock:
    match = _HOP_BLOCK_RE.match(line)
    if match is None:
        raise ValueError(f"无法解析条目块标题: {line}")
    item_id, attrs_raw = match.groups()
    attrs: dict[str, str] = {}
    for chunk in attrs_raw.split(", "):
        key, _, value = chunk.partition("=")
        attrs[key.strip()] = value.strip()
    if "op" not in attrs:
        raise ValueError(f"条目块缺少 op: {line}")
    state = attrs.get("state")
    if state == "space":
        state = " "
    return HopBlock(
        item_id=item_id,
        op=attrs["op"],
        status=attrs.get("status"),
        a_state=state,
        from_items=[p for p in attrs.get("from", "").split("+") if p],
        origin=attrs.get("origin"),
    )


def parse_hop_md(text: str) -> HopDoc:
    """解析 hops/hop-NNN.md（含零块 hop）；首行必须是转义 JSON 注释头。"""
    lines = text.split("\n")
    if not lines or not lines[0].startswith(_HOP_HEADER_PREFIX) or not lines[0].endswith(_HOP_HEADER_SUFFIX):
        raise ValueError("hop 首行必须是 <!-- topicdock-hop: ... --> JSON 注释头")
    payload = lines[0][len(_HOP_HEADER_PREFIX):-len(_HOP_HEADER_SUFFIX)]
    header = json.loads(payload)
    if not isinstance(header, dict):
        raise ValueError("hop 头必须是 JSON 对象")

    hop = HopDoc(header=header)
    current: HopBlock | None = None
    field_name: str | None = None
    field_lines: list[str] = []

    def _flush_field() -> None:
        nonlocal field_name, field_lines
        if current is not None and field_name is not None:
            current.fields[field_name] = "\n".join(field_lines)
        field_name, field_lines = None, []

    for line in lines[1:]:
        if line == "":
            continue
        if line.startswith("### ["):
            _flush_field()
            current = _parse_block_title(line)
            hop.blocks.append(current)
            continue
        if line.startswith("- ") and current is not None:
            _flush_field()
            name, _, value = line[2:].partition(": ")
            field_name, field_lines = name, [value]
            continue
        if field_name is not None and line.startswith("  "):
            content = line[2:]
            if content.startswith("\\### ["):
                content = "### [" + content[len("\\### ["):]
            field_lines.append(content)
            continue
        # 其余行（# Hop 标题等）忽略
    _flush_field()
    return hop


# ---------- 位置无关 Merkle 身份（D8） ----------

def _parse_origin(origin: str | None) -> tuple[str, str, str] | None:
    """解析 origin 属性 `<topic>:<item>@<hop>`；非法/缺失 → None。"""
    if not origin:
        return None
    match = re.fullmatch(r"([A-Za-z0-9-]+):([CRQA]\d+)@(H\d+)", str(origin))
    if match is None:
        return None
    return match.group(1), match.group(2), match.group(3)


def compute_hop_oid(hop: HopDoc) -> str:
    """位置无关 Merkle 内容哈希（design §4.2(3)）：固定 13 键 + 域分隔 SHA-256。

    局部路由槽位（hop_id / parents / topic_origin / block.origin / hop_oid）不入键，
    跨库重编号或撞名改名后恒等；先经 render/parse 归一化以保证与存量旧跳同口径。
    """
    norm_hop = parse_hop_md(render_hop_md(hop))
    header = norm_hop.header
    try:
        version = int(header.get("v", 1))
    except (TypeError, ValueError):
        version = 1
    topic_uid = header.get("topic_uid")
    if not isinstance(topic_uid, str):
        topic_uid = ""
    parent_oids_raw = header.get("parent_oids")
    parent_oids = (
        [str(x) for x in parent_oids_raw]
        if isinstance(parent_oids_raw, list) else []
    )
    model = header.get("model")
    model = model.strip() if isinstance(model, str) else ""
    artifacts = [
        {
            "name": str(artifact.get("name", "")),
            "path": str(artifact.get("path", "")),
            "note": str(artifact.get("note", "") or ""),
        }
        for artifact in (header.get("artifacts") or [])
        if isinstance(artifact, dict)
    ]
    origin_oids_raw = header.get("origin_oids")
    if isinstance(origin_oids_raw, dict):
        origin_oids = {
            key: value
            for key, value in sorted(
                (str(k), str(v)) for k, v in origin_oids_raw.items()
            )
        }
    else:
        origin_oids = {}

    blocks = []
    for block in norm_hop.blocks:
        if block.a_state is None:
            a_state = None
        elif block.a_state in (" ", "space"):
            a_state = " "
        else:
            a_state = str(block.a_state)
        parsed_origin = _parse_origin(block.origin)
        blocks.append({
            "item_id": str(block.item_id),
            "op": str(block.op),
            "status": str(block.status) if block.status else None,
            "a_state": a_state,
            "from_items": [str(x) for x in (block.from_items or [])],
            "origin_item": parsed_origin[1] if parsed_origin else "",
            "fields": {
                name: str(block.fields[name])
                for name in _HOP_FIELD_ORDER if name in block.fields
            },
        })

    payload = {
        "v": version,
        "topic_uid": topic_uid,
        "title": str(header.get("title", "")),
        "parent_oids": parent_oids,
        "session_id": str(header.get("session_id", "")),
        "created_at": str(header.get("created_at", "")),
        "actor": str(header.get("actor", "")),
        "model": model,
        "summary": str(header.get("summary", "")),
        "next_focus": str(header.get("next_focus", "")),
        "artifacts": artifacts,
        "origin_oids": origin_oids,
        "blocks": blocks,
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    digest = hashlib.sha256(b"topicdock-hop-oid:v1\0" + encoded).hexdigest()
    return "v1:" + digest


# ---------- 共享重放内核（D-P22） ----------

def _track_of(item_id: str) -> str:
    return item_id[:1].upper()


def _find_item(doc: TopicDoc, item_id: str) -> TopicItem | None:
    for item in doc.items.get(_track_of(item_id), []):
        if item.item_id == item_id:
            return item
    return None


def _require_item(doc: TopicDoc, item_id: str, track: str | None = None) -> TopicItem:
    item = _find_item(doc, item_id)
    if item is None:
        raise ValueError(f"条目不存在: {item_id}")
    if track is not None and item.track != track:
        raise ValueError(f"条目 {item_id} 不在 {track} 轨（实际 {item.track}）")
    return item


def _note_seq(ctx: ApplyContext, item_id: str) -> None:
    track = _track_of(item_id)
    digits = item_id[1:]
    if track in _TRACKS and digits.isdigit():
        ctx.new_seq[track] = max(ctx.new_seq.get(track, 0), int(digits))


def _basis_from_fields(fields: dict[str, str]) -> str | None:
    for key in ("一句话依据", "一句话原因", "断点"):
        if fields.get(key):
            return fields[key]
    return None


def _evidence_from_fields(fields: dict[str, str], status: str | None) -> str:
    if status == "verified" and fields.get("核心证据 (verified)"):
        return fields["核心证据 (verified)"]
    if status == "inferred" and fields.get("核心证据 (inferred)"):
        return fields["核心证据 (inferred)"]
    return fields.get("核心证据 (verified)") or fields.get("核心证据 (inferred)") or ""


def _item_from_block(block: HopBlock) -> TopicItem:
    track = _track_of(block.item_id)
    return TopicItem(
        item_id=block.item_id,
        track=track,
        statement=block.fields.get("结论正文", ""),
        a_state=block.a_state if track == "A" else None,
        evidence_status=block.status,
        basis=_basis_from_fields(block.fields),
        rationale=block.fields.get("推导与权衡", ""),
        evidence_detail=_evidence_from_fields(block.fields, block.status),
        review_cond=block.fields.get("重审条件", ""),
    )


def _apply_fields_to_item(item: TopicItem, block: HopBlock) -> None:
    fields = block.fields
    if fields.get("结论正文"):
        item.statement = fields["结论正文"]
    basis = _basis_from_fields(fields)
    if basis is not None:
        item.basis = basis
    if fields.get("推导与权衡"):
        item.rationale = fields["推导与权衡"]
    detail = _evidence_from_fields(fields, block.status)
    if detail:
        item.evidence_detail = detail
    if fields.get("重审条件"):
        item.review_cond = fields["重审条件"]
    if block.status is not None:
        item.evidence_status = block.status
    if block.a_state is not None and item.track == "A":
        item.a_state = block.a_state


def apply_hop_block(doc: TopicDoc, block: HopBlock, ctx: ApplyContext) -> None:
    """条目级唯一状态转移内核（D-P22）：7 种 op 对 TopicDoc.items 的转移。"""
    op = block.op
    if op in ("create", "inherit"):
        if _find_item(doc, block.item_id) is not None:
            raise ValueError(f"条目已存在: {block.item_id}")
        item = _item_from_block(block)
        item.trace_records.append(ctx.hop_id)
        doc.items.setdefault(item.track, []).append(item)
        _note_seq(ctx, block.item_id)
    elif op == "update":
        item = _require_item(doc, block.item_id)
        _apply_fields_to_item(item, block)
        item.trace_records.append(ctx.hop_id)
    elif op == "overturn":
        if not block.from_items:
            raise ValueError("overturn 块缺少 from")
        _require_item(doc, block.from_items[0], track="C")
        doc.items["C"] = [i for i in doc.items["C"] if i.item_id != block.from_items[0]]
        item = _item_from_block(block)
        item.trace_records.append(ctx.hop_id)
        doc.items["R"].append(item)
        _note_seq(ctx, block.item_id)
    elif op == "resolve":
        if not block.from_items:
            raise ValueError("resolve 块缺少 from")
        source = block.from_items[0]
        _require_item(doc, source, track="Q")
        doc.items["Q"] = [i for i in doc.items["Q"] if i.item_id != source]
        if block.item_id != source:
            # resolve 的块同时新建结果条目（design §4.3(1) 状态转移矩阵），
            # 使冷重建可从分片无损重放 item_links 所需语义。
            item = _item_from_block(block)
            if item.track not in _TRACKS:
                raise ValueError(f"resolve 结果条目轨道非法: {block.item_id}")
            item.trace_records.append(ctx.hop_id)
            doc.items[item.track].append(item)
            _note_seq(ctx, block.item_id)
    elif op == "fold":
        if not block.from_items:
            raise ValueError("fold 块缺少 from")
        for from_id in block.from_items:
            _require_item(doc, from_id, track="A")
        removed = {i for i in block.from_items}
        doc.items["A"] = [i for i in doc.items["A"] if i.item_id not in removed]
        item = _item_from_block(block)
        item.a_state = "x"
        item.trace_records.append(ctx.hop_id)
        doc.items["A"].append(item)
        _note_seq(ctx, block.item_id)
    elif op == "retract":
        if _find_item(doc, block.item_id) is None:
            raise ValueError(f"条目不存在: {block.item_id}")
        track = _track_of(block.item_id)
        doc.items[track] = [i for i in doc.items.get(track, []) if i.item_id != block.item_id]
    else:
        raise ValueError(f"未知 op: {op}")


def apply_hop(doc: TopicDoc, hop_header: dict, blocks: list[HopBlock]) -> None:
    """提交级唯一内核（D-P22）：逐块转移 + 头部级字段设置，正反两路共用。"""
    ctx = ApplyContext(hop_id=str(hop_header.get("hop_id", "")), new_seq=dict(doc.next_seq))
    for block in blocks:
        apply_hop_block(doc, block, ctx)
    doc.next_seq = dict(ctx.new_seq)
    doc.title = str(hop_header.get("title", doc.title))
    doc.artifacts = [
        (str(a.get("name", "")), str(a.get("path", "")), a.get("note") or "")
        for a in hop_header.get("artifacts", [])
    ]
    doc.head_hop = str(hop_header.get("hop_id", doc.head_hop))
    doc.updated_at = str(hop_header.get("created_at", doc.updated_at))
    doc.last_actor = str(hop_header.get("actor", doc.last_actor))
    doc.latest = LatestHop(
        hop_id=str(hop_header.get("hop_id", "")),
        updated_at=str(hop_header.get("created_at", "")),
        actor=str(hop_header.get("actor", "")),
        parents=[str(p) for p in hop_header.get("parents", [])],
        sha12=str(hop_header.get("sha12", "")),
        summary=str(hop_header.get("summary", "")),
        next_focus=str(hop_header.get("next_focus", "")),
    )


# ===================== L2: KnowledgeCodec =====================

_KNOWLEDGE_FRONTMATTER_KEYS = (
    "schema_version", "k_uid", "k_slug", "rev_seq", "title", "domain",
    "aliases", "valid_for", "head_rev_oid", "parent_oids", "ancestor_oids",
    "absorbed_uids", "sec_last_rev", "updated_at", "last_actor", "last_model",
)

_KNOWLEDGE_SECTION_RE = re.compile(
    r"^### \[([A-Za-z0-9_]+)\] \(role=([A-Za-z0-9_-]+)\) (.*)$"
)
# 写时硬校验字符类与磁盘语法（_KNOWLEDGE_SECTION_RE）100% 一致：
# sec_id 无连字符，role 有连字符；fullmatch 拒绝空串/空白/非 ASCII/尾随换行。
_KNOWLEDGE_SEC_ID_RE = re.compile(r"^[A-Za-z0-9_]+$")
_KNOWLEDGE_ROLE_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_KNOWLEDGE_EXAMPLE_RE = re.compile(r"^- 典型例证 (\d+): (.*)$")
_KNOWLEDGE_RELATION_RE = re.compile(
    r"^- \[([a-z0-9_]+)\] (\S+) \(([0-9a-f]{32})\)(?: — (.*))?$"
)
_KNOWLEDGE_ORIGIN_RE = re.compile(r"^- (\S+) \(([0-9a-f]{32})\)(?: — (.*))?$")

_KREV_HEADER_PREFIX = "<!-- topicdock-krev: "
_KREV_HEADER_SUFFIX = " -->"

_KNOWLEDGE_PATCH_KEYS = frozenset({
    "schema_version", "k_uid", "k_slug", "rev_seq", "title", "domain",
    "aliases", "summary", "valid_for", "head_rev_oid", "parent_oids",
    "ancestor_oids", "absorbed_uids", "sec_last_rev", "updated_at",
    "last_actor", "last_model", "relations", "origin_topics",
})


# ---------- Knowledge 数据结构 ----------

@dataclass
class KnowledgeSection:
    sec_id: str = ""
    title: str = ""
    role: str = ""
    insight: str = ""
    body: str = ""
    examples: list[dict] = field(default_factory=list)


@dataclass
class KnowledgeDoc:
    schema_version: int = SUPPORTED_SCHEMA_VERSION
    k_uid: str = ""
    k_slug: str = ""
    rev_seq: int = 1
    title: str = ""
    domain: str = ""
    aliases: list[str] = field(default_factory=list)
    summary: str = ""
    valid_for: str = ""
    head_rev_oid: str = ""
    parent_oids: list[str] = field(default_factory=list)
    ancestor_oids: list[str] = field(default_factory=list)
    absorbed_uids: list[str] = field(default_factory=list)
    sec_last_rev: dict[str, dict] = field(default_factory=dict)
    updated_at: str = ""
    last_actor: str = ""
    last_model: str = ""
    relations: list[dict] = field(default_factory=list)
    origin_topics: list[dict] = field(default_factory=list)
    sections: list[KnowledgeSection] = field(default_factory=list)
    frontmatter_extra: dict[str, str] = field(default_factory=dict)


@dataclass
class KRevDelta:
    header: dict = field(default_factory=dict)
    sections: list[KnowledgeSection] = field(default_factory=list)


# ---------- 字段归一化 ----------

def _knowledge_required(raw: dict, key: str) -> str:
    """模板必需 frontmatter 键；缺失即 fail-fast（供 L4 损坏隔离消费）。"""
    if key not in raw:
        raise ValueError(f"knowledge frontmatter 缺少必需键: {key}")
    return raw[key]


def _knowledge_required_text(raw: dict, key: str) -> str:
    value = _knowledge_required(raw, key)
    if value.startswith('"'):
        try:
            parsed = json.loads(value)
        except ValueError as exc:
            raise ValueError(f"knowledge frontmatter {key} JSON 非法") from exc
        if not isinstance(parsed, str):
            raise ValueError(f"knowledge frontmatter {key} 必须是字符串")
        return parsed
    return value


def _knowledge_required_int(raw: dict, key: str) -> int:
    value = _knowledge_required(raw, key)
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"knowledge frontmatter {key} 必须是整数") from exc


def _knowledge_required_str_list(raw: dict, key: str) -> list[str]:
    value = _knowledge_required(raw, key)
    try:
        parsed = json.loads(value)
    except ValueError as exc:
        raise ValueError(f"knowledge frontmatter {key} JSON 非法") from exc
    if not isinstance(parsed, list) or any(
        not isinstance(item, str) for item in parsed
    ):
        raise ValueError(f"knowledge frontmatter {key} 必须是字符串数组")
    return list(parsed)


def _knowledge_required_dict(raw: dict, key: str) -> dict:
    value = _knowledge_required(raw, key)
    try:
        parsed = json.loads(value)
    except ValueError as exc:
        raise ValueError(f"knowledge frontmatter {key} JSON 非法") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"knowledge frontmatter {key} 必须是对象")
    return parsed


def _knowledge_int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _knowledge_example_payload(example) -> dict:
    data = example if isinstance(example, dict) else {}
    return {
        "title": str(data.get("title", "")),
        "scenario": str(data.get("scenario", "")),
        "takeaway": str(data.get("takeaway", "")),
    }


def _knowledge_relation_payload(relation) -> dict:
    data = relation if isinstance(relation, dict) else {}
    return {
        "type": str(data.get("type", data.get("rel_type", ""))),
        "target_uid": str(data.get("target_uid", "")),
        "note": str(data.get("note", "") or ""),
    }


def _knowledge_origin_uid(origin) -> str:
    data = origin if isinstance(origin, dict) else {}
    return str(data.get("topic_uid", "") or "")


def _flatten_knowledge_text(text) -> str:
    return str(text).replace("\n", " ").replace("\r", " ")


# ---------- 渲染 ----------

def _render_knowledge_section(section: KnowledgeSection) -> list[str]:
    lines = [
        f"### [{section.sec_id}] (role={section.role})"
        f" {_flatten_knowledge_text(section.title)}",
        f"- 核心洞察: {_flatten_knowledge_text(section.insight)}",
    ]
    body_lines = str(section.body).split("\n")
    lines.append(f"- 正文: {body_lines[0]}")
    for continuation in body_lines[1:]:
        if continuation.startswith(("#", "-", "\\")):
            continuation = "\\" + continuation
        lines.append("  " + continuation)
    for index, example in enumerate(section.examples, 1):
        payload = _knowledge_example_payload(example)
        lines.append(f"- 典型例证 {index}: {_flatten_knowledge_text(payload['title'])}")
        lines.append(f"  - 场景: {_flatten_knowledge_text(payload['scenario'])}")
        lines.append(f"  - 结论: {_flatten_knowledge_text(payload['takeaway'])}")
    return lines


def render_knowledge_md(doc: KnowledgeDoc) -> str:
    """渲染 `knowledge/<k_slug>.md`：frontmatter 持久化全部 17 键哈希入参。"""
    aliases = sorted({str(alias) for alias in doc.aliases})
    out = [
        "---",
        f"schema_version: {_knowledge_int(doc.schema_version, SUPPORTED_SCHEMA_VERSION)}",
        f"k_uid: {json.dumps(str(doc.k_uid), ensure_ascii=False)}",
        f"k_slug: {doc.k_slug}",
        f"rev_seq: {_knowledge_int(doc.rev_seq, 1)}",
        f"title: {json.dumps(str(doc.title), ensure_ascii=False)}",
        f"domain: {doc.domain}",
        "aliases: " + json.dumps(aliases, ensure_ascii=False),
        f"valid_for: {json.dumps(str(doc.valid_for), ensure_ascii=False)}",
        f"head_rev_oid: {json.dumps(str(doc.head_rev_oid), ensure_ascii=False)}",
        "parent_oids: " + json.dumps(
            [str(oid) for oid in doc.parent_oids], ensure_ascii=False
        ),
        "ancestor_oids: " + json.dumps(
            [str(oid) for oid in doc.ancestor_oids], ensure_ascii=False
        ),
        "absorbed_uids: " + json.dumps(
            sorted({str(uid) for uid in doc.absorbed_uids}), ensure_ascii=False
        ),
        "sec_last_rev: " + json.dumps(
            doc.sec_last_rev, ensure_ascii=False, sort_keys=True
        ),
        f"updated_at: {doc.updated_at}",
        f"last_actor: {doc.last_actor}",
        f"last_model: {json.dumps(str(doc.last_model), ensure_ascii=False)}",
    ]
    for key, value in doc.frontmatter_extra.items():
        if key in _KNOWLEDGE_FRONTMATTER_KEYS:
            continue
        out.append(f"{key}: {value}")
    out.extend([
        "---",
        "",
        "## 1. 知识脉络总纲 (Pedagogical Spine)",
        f"- 核心定论 (Summary): {_flatten_knowledge_text(doc.summary)}",
        "- 章节脉络 (Chapters):",
    ])
    for section in doc.sections:
        out.append(
            f"  - [{section.sec_id}] {_flatten_knowledge_text(section.title)}"
            f" ({section.role}) — {_flatten_knowledge_text(section.insight)}"
        )
    out.extend(["", "## 2. 专题教程正文 (Tutorial Chapters)"])
    for section in doc.sections:
        out.append("")
        out.extend(_render_knowledge_section(section))
    out.extend([
        "",
        "## 3. 知识关系与溯源锚点 (Relations & Frozen Provenance)",
        "",
        "### 关联知识边 (Semantic Relations)",
    ])
    for relation in doc.relations:
        payload = _knowledge_relation_payload(relation)
        data = relation if isinstance(relation, dict) else {}
        line = (
            f"- [{payload['type']}] {str(data.get('target_slug', ''))}"
            f" ({payload['target_uid']})"
        )
        if payload["note"]:
            line += f" — {_flatten_knowledge_text(payload['note'])}"
        out.append(line)
    out.extend(["", "### 冻结来源锚点 (Frozen Origin Topics)"])
    for origin in doc.origin_topics:
        data = origin if isinstance(origin, dict) else {}
        line = f"- {str(data.get('topic_id', ''))} ({_knowledge_origin_uid(origin)})"
        summary = str(data.get("summary", "") or "")
        if summary:
            line += f" — {_flatten_knowledge_text(summary)}"
        out.append(line)
    out.append("")
    return "\n".join(out)


# ---------- 解析 ----------

def _parse_knowledge_sections(lines: list[str]) -> list[KnowledgeSection]:
    """解析章节块序列（`### [S1] (role=...) 标题` + 核心洞察/正文/典型例证）。"""
    sections: list[KnowledgeSection] = []
    current: KnowledgeSection | None = None
    example: dict | None = None
    body_lines: list[str] = []
    body_captured = False
    body_active = False

    def _flush_body() -> None:
        nonlocal body_lines, body_captured, body_active
        if current is not None and not body_captured:
            current.body = "\n".join(body_lines)
            body_captured = True
        body_lines = []
        body_active = False

    for line in lines:
        stripped = line.strip()
        if not stripped:
            # 正文内的空续行渲染为两空格缩进；结构空行不缩进，二者严格区分。
            if body_active and line.startswith("  "):
                body_lines.append(line[2:])
            continue
        heading = _KNOWLEDGE_SECTION_RE.match(stripped)
        if heading is not None:
            _flush_body()
            current = KnowledgeSection(
                sec_id=heading.group(1),
                role=heading.group(2),
                title=heading.group(3),
            )
            sections.append(current)
            example = None
            body_lines, body_captured = [], False
            continue
        if current is None:
            continue
        if stripped.startswith("- 核心洞察: "):
            current.insight = stripped[len("- 核心洞察: "):]
            continue
        # 首行为空时渲染为 "- 正文: "（尾部空格）；必须用原始行判定，
        # 否则 strip() 后不再匹配前缀，空首行无法进入正文捕获态。
        if line.startswith("- 正文: "):
            body_lines = [line[len("- 正文: "):]]
            body_captured = False
            body_active = True
            continue
        example_match = _KNOWLEDGE_EXAMPLE_RE.match(stripped)
        if example_match is not None:
            _flush_body()
            example = {
                "title": example_match.group(2),
                "scenario": "",
                "takeaway": "",
            }
            current.examples.append(example)
            continue
        if example is not None and stripped.startswith("- 场景: "):
            example["scenario"] = stripped[len("- 场景: "):]
            continue
        if example is not None and stripped.startswith("- 结论: "):
            example["takeaway"] = stripped[len("- 结论: "):]
            continue
        if body_active and example is None and line.startswith("  "):
            content = line[2:]
            if content.startswith("\\"):
                content = content[1:]
            body_lines.append(content)
    _flush_body()
    return sections


def parse_knowledge_md(text: str) -> KnowledgeDoc:
    """解析 `knowledge/<k_slug>.md`；未知 frontmatter 键原样保留透传。"""
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        raise ValueError("knowledge md 必须以 --- frontmatter 开始")
    frontmatter_end = None
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            frontmatter_end = index
            break
    if frontmatter_end is None:
        raise ValueError("knowledge md frontmatter 未闭合")

    raw: dict[str, str] = {}
    for line in lines[1:frontmatter_end]:
        if not line.strip():
            continue
        key, _, value = line.partition(": ")
        raw[key.strip()] = value.strip()

    sec_last_rev_raw = _knowledge_required_dict(raw, "sec_last_rev")
    sec_last_rev: dict[str, dict] = {}
    for sec_id, entry in sec_last_rev_raw.items():
        if not isinstance(entry, dict):
            raise ValueError(f"knowledge sec_last_rev.{sec_id} 必须是对象")
        if "rev_oid" not in entry or "rev_seq" not in entry:
            raise ValueError(
                f"knowledge sec_last_rev.{sec_id} 缺少 rev_oid/rev_seq"
            )
        if not isinstance(entry["rev_oid"], str):
            raise ValueError(
                f"knowledge sec_last_rev.{sec_id}.rev_oid 必须是字符串"
            )
        if type(entry["rev_seq"]) is not int:
            raise ValueError(
                f"knowledge sec_last_rev.{sec_id}.rev_seq 必须是整数"
            )
        sec_last_rev[str(sec_id)] = {
            "rev_oid": entry["rev_oid"],
            "rev_seq": entry["rev_seq"],
        }

    section_start = None
    section_end = None
    relations_start = None
    for index in range(frontmatter_end + 1, len(lines)):
        stripped = lines[index].strip()
        if stripped.startswith("## 2."):
            section_start = index
        elif stripped.startswith("## 3."):
            section_end = index
            relations_start = index

    spine_end = section_start if section_start is not None else len(lines)
    summary = ""
    for line in lines[frontmatter_end + 1:spine_end]:
        stripped = line.strip()
        if stripped.startswith("- 核心定论 (Summary): "):
            summary = stripped[len("- 核心定论 (Summary): "):]

    sections: list[KnowledgeSection] = []
    if section_start is not None:
        stop = section_end if section_end is not None else len(lines)
        sections = _parse_knowledge_sections(lines[section_start + 1:stop])

    relations: list[dict] = []
    origin_topics: list[dict] = []
    if relations_start is not None:
        subtrack = None
        for line in lines[relations_start + 1:]:
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("### 关联知识边"):
                subtrack = "relations"
                continue
            if stripped.startswith("### 冻结来源锚点"):
                subtrack = "origins"
                continue
            if not stripped.startswith("- "):
                continue
            if subtrack == "relations":
                match = _KNOWLEDGE_RELATION_RE.match(stripped)
                if match is not None:
                    relations.append({
                        "type": match.group(1),
                        "target_slug": match.group(2),
                        "target_uid": match.group(3),
                        "note": match.group(4) or "",
                    })
            elif subtrack == "origins":
                match = _KNOWLEDGE_ORIGIN_RE.match(stripped)
                if match is not None:
                    origin_topics.append({
                        "topic_id": match.group(1),
                        "topic_uid": match.group(2),
                        "summary": match.group(3) or "",
                    })

    return KnowledgeDoc(
        schema_version=_knowledge_required_int(raw, "schema_version"),
        k_uid=_knowledge_required_text(raw, "k_uid"),
        k_slug=_knowledge_required(raw, "k_slug"),
        rev_seq=_knowledge_required_int(raw, "rev_seq"),
        title=_knowledge_required_text(raw, "title"),
        domain=_knowledge_required(raw, "domain"),
        aliases=_knowledge_required_str_list(raw, "aliases"),
        summary=summary,
        valid_for=_knowledge_required_text(raw, "valid_for"),
        head_rev_oid=_knowledge_required_text(raw, "head_rev_oid"),
        parent_oids=_knowledge_required_str_list(raw, "parent_oids"),
        ancestor_oids=_knowledge_required_str_list(raw, "ancestor_oids"),
        absorbed_uids=_knowledge_required_str_list(raw, "absorbed_uids"),
        sec_last_rev=sec_last_rev,
        updated_at=_knowledge_required(raw, "updated_at"),
        last_actor=_knowledge_required(raw, "last_actor"),
        last_model=_knowledge_required_text(raw, "last_model"),
        relations=relations,
        origin_topics=origin_topics,
        sections=sections,
        frontmatter_extra={
            key: value for key, value in raw.items()
            if key not in _KNOWLEDGE_FRONTMATTER_KEYS
        },
    )


# ---------- 17 键位置无关哈希 ----------

def _krev_payload(doc: KnowledgeDoc) -> dict:
    sections = [
        {
            "sec_id": str(section.sec_id),
            "title": str(section.title),
            "role": str(section.role),
            "insight": str(section.insight),
            "body": str(section.body),
            "examples": [
                _knowledge_example_payload(example)
                for example in section.examples
            ],
        }
        for section in doc.sections
    ]
    relations = sorted(
        (_knowledge_relation_payload(relation) for relation in doc.relations),
        key=lambda item: (item["type"], item["target_uid"]),
    )
    return {
        "v": _knowledge_int(doc.schema_version, SUPPORTED_SCHEMA_VERSION),
        "k_uid": str(doc.k_uid),
        "rev_seq": _knowledge_int(doc.rev_seq, 1),
        "title": str(doc.title),
        "domain": str(doc.domain),
        "aliases": sorted({str(alias) for alias in doc.aliases}),
        "summary": str(doc.summary),
        "valid_for": str(doc.valid_for),
        "parent_oids": [str(oid) for oid in doc.parent_oids],
        "absorbed_uids": sorted({str(uid) for uid in doc.absorbed_uids}),
        "relations": relations,
        "origin_topic_uids": sorted(
            {_knowledge_origin_uid(origin) for origin in doc.origin_topics}
        ),
        "section_order": [str(section.sec_id) for section in doc.sections],
        "updated_at": str(doc.updated_at),
        "last_actor": str(doc.last_actor),
        "last_model": str(doc.last_model),
        "sections": sections,
    }


def compute_krev_oid(doc: KnowledgeDoc) -> str:
    """17 键位置无关 Merkle 哈希：先经 render/parse 归一化，剥离全部 slug/hop_oid。"""
    norm = parse_knowledge_md(render_knowledge_md(doc))
    encoded = json.dumps(
        _krev_payload(norm), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    digest = hashlib.sha256(b"topicdock-krev-oid:v1\0" + encoded).hexdigest()
    return "v1:" + digest


# ---------- k_revs/krev-<oid16>.md ----------

def _canonical_krev_json(header: dict) -> str:
    text = json.dumps(header, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return text.replace("--", "-\\u002d").replace("<", "\\u003c").replace(">", "\\u003e")


def render_krev_md(delta: KRevDelta) -> str:
    head_rev_oid = str(delta.header.get("head_rev_oid", ""))
    lines = [
        f"{_KREV_HEADER_PREFIX}{_canonical_krev_json(delta.header)}{_KREV_HEADER_SUFFIX}",
        "",
        f"# Knowledge Revision {head_rev_oid[3:19]}",
    ]
    for section in delta.sections:
        lines.append("")
        lines.extend(_render_knowledge_section(section))
    return "\n".join(lines) + "\n"


def parse_krev_md(text: str) -> KRevDelta:
    """解析 krev 缓冲分片；首行必须是转义 JSON 注释头。"""
    lines = text.split("\n")
    if (
        not lines
        or not lines[0].startswith(_KREV_HEADER_PREFIX)
        or not lines[0].endswith(_KREV_HEADER_SUFFIX)
    ):
        raise ValueError("krev 首行必须是 <!-- topicdock-krev: ... --> JSON 注释头")
    payload = lines[0][len(_KREV_HEADER_PREFIX):-len(_KREV_HEADER_SUFFIX)]
    header = json.loads(payload)
    if not isinstance(header, dict):
        raise ValueError("krev 头必须是 JSON 对象")
    return KRevDelta(header=header, sections=_parse_knowledge_sections(lines[1:]))


def krev_file_name(head_rev_oid: str) -> str:
    """krev 分片名：取 `head_rev_oid[3:19]`（`v1:` 之后 16 位小写 hex）。"""
    return "krev-" + str(head_rev_oid)[3:19] + ".md"


# ---------- 写时限长与粒度护栏（N7a） ----------

def _validate_knowledge_max(label: str, value, limit: int) -> None:
    if len(str(value)) > limit:
        raise InvalidInput(f"knowledge {label} 超过 {limit} 字上限")


def validate_knowledge_doc(doc: KnowledgeDoc) -> None:
    """N7a 字段正则/限长 + 3–8 节护栏 + 例证上限 + mechanism 必配算例。"""
    if re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", str(doc.k_slug)) is None:
        raise InvalidInput(f"knowledge k_slug 非法: {doc.k_slug!r}")
    if re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", str(doc.domain)) is None:
        raise InvalidInput(f"knowledge domain 非法: {doc.domain!r}")
    _validate_knowledge_max("title", doc.title, 60)
    _validate_knowledge_max("summary", doc.summary, 120)
    _validate_knowledge_max("valid_for", doc.valid_for, 120)

    aliases = list(doc.aliases)
    if len(aliases) > 6:
        raise InvalidInput("knowledge aliases 超过 6 项上限")
    for alias in aliases:
        _validate_knowledge_max("alias", alias, 20)

    sections = list(doc.sections)
    if not 1 <= len(sections) <= 8:
        raise InvalidInput("knowledge 章节数必须在 1..8 之间（目标 3–6 节，超 8 节请拆包）")
    for section in sections:
        if not isinstance(section.sec_id, str) or _KNOWLEDGE_SEC_ID_RE.fullmatch(
            section.sec_id
        ) is None:
            raise InvalidInput(f"knowledge 章节 sec_id 非法: {section.sec_id!r}")
        if not isinstance(section.role, str) or _KNOWLEDGE_ROLE_RE.fullmatch(
            section.role
        ) is None:
            raise InvalidInput(
                f"knowledge 章节 {section.sec_id!r} role 非法: {section.role!r}"
            )
        _validate_knowledge_max("section title", section.title, 36)
        _validate_knowledge_max("section insight", section.insight, 80)
        examples = list(section.examples)
        if len(examples) > 2:
            raise InvalidInput(f"knowledge 章节 {section.sec_id} 例证超过 2 个上限")
        if section.role == "mechanism" and not examples:
            raise InvalidInput(
                f"knowledge 机制节 {section.sec_id} 必须至少配置 1 个算例"
            )
        total_chars = 0
        for example in examples:
            payload = _knowledge_example_payload(example)
            total_chars += (
                len(payload["title"])
                + len(payload["scenario"])
                + len(payload["takeaway"])
            )
        if total_chars > 800:
            raise InvalidInput(
                f"knowledge 章节 {section.sec_id} 例证总字数超过 800 上限"
            )

    for relation in doc.relations:
        _validate_knowledge_max(
            "relation note", _knowledge_relation_payload(relation)["note"], 120
        )
    for origin in doc.origin_topics:
        data = origin if isinstance(origin, dict) else {}
        _validate_knowledge_max("origin summary", data.get("summary", ""), 120)


# ---------- 章节增量合并 ----------

def _knowledge_section_from_payload(payload) -> KnowledgeSection:
    if not isinstance(payload, dict):
        raise InvalidInput(f"upsert_section 必须是对象: {payload!r}")
    # 原始值先校验再使用：严防 None 被 str(None) 变 'None' 绕过字符集。
    raw_sec_id = payload.get("sec_id")
    if not isinstance(raw_sec_id, str) or not raw_sec_id:
        raise InvalidInput("upsert_section 缺少 sec_id")
    if _KNOWLEDGE_SEC_ID_RE.fullmatch(raw_sec_id) is None:
        raise InvalidInput(f"upsert_section sec_id 非法: {raw_sec_id!r}")
    raw_role = payload.get("role")
    if not isinstance(raw_role, str) or _KNOWLEDGE_ROLE_RE.fullmatch(raw_role) is None:
        raise InvalidInput(f"upsert_section 章节 {raw_sec_id} role 非法: {raw_role!r}")
    sec_id = raw_sec_id
    examples = payload.get("examples", []) or []
    if not isinstance(examples, list):
        raise InvalidInput("upsert_section examples 必须是数组")
    return KnowledgeSection(
        sec_id=sec_id,
        title=str(payload.get("title", "")),
        role=raw_role,
        insight=str(payload.get("insight", "")),
        body=str(payload.get("body", "")),
        examples=[_knowledge_example_payload(example) for example in examples],
    )


def _upsert_knowledge_section(doc: KnowledgeDoc, payload) -> None:
    section = _knowledge_section_from_payload(payload)
    for index, existing in enumerate(doc.sections):
        if existing.sec_id == section.sec_id:
            doc.sections[index] = section
            return
    doc.sections.append(section)


def apply_krev_mutations(doc: KnowledgeDoc, mutations: dict) -> KnowledgeDoc:
    """章节增量合并：upsert_section / delete_section / reorder_sections / patch_meta。"""
    if not isinstance(mutations, dict):
        raise InvalidInput("knowledge mutations 必须是对象")
    allowed = {"upsert_section", "delete_section", "reorder_sections", "patch_meta"}
    unknown = [key for key in mutations if key not in allowed]
    if unknown:
        raise InvalidInput(f"未知 knowledge mutation: {unknown[0]}")

    upserts = mutations.get("upsert_section")
    if upserts is not None:
        payloads = upserts if isinstance(upserts, list) else [upserts]
        for payload in payloads:
            _upsert_knowledge_section(doc, payload)

    delete_value = mutations.get("delete_section")
    if delete_value is not None:
        sec_ids = delete_value if isinstance(delete_value, list) else [delete_value]
        removed = {str(sec_id) for sec_id in sec_ids}
        doc.sections = [
            section for section in doc.sections if section.sec_id not in removed
        ]
        for sec_id in removed:
            doc.sec_last_rev.pop(sec_id, None)

    reorder_value = mutations.get("reorder_sections")
    if reorder_value is not None:
        if not isinstance(reorder_value, list):
            raise InvalidInput("reorder_sections 必须是数组")
        by_id = {section.sec_id: section for section in doc.sections}
        ordered: list[KnowledgeSection] = []
        seen: set[str] = set()
        for raw_id in reorder_value:
            sec_id = str(raw_id)
            if sec_id in seen:
                continue
            if sec_id not in by_id:
                raise InvalidInput(f"reorder_sections 引用未知章节: {sec_id}")
            ordered.append(by_id[sec_id])
            seen.add(sec_id)
        ordered.extend(
            section for section in doc.sections if section.sec_id not in seen
        )
        doc.sections = ordered

    patch = mutations.get("patch_meta")
    if patch is not None:
        if not isinstance(patch, dict):
            raise InvalidInput("patch_meta 必须是对象")
        for key, value in patch.items():
            if key not in _KNOWLEDGE_PATCH_KEYS:
                raise InvalidInput(f"patch_meta 不允许的键: {key}")
            setattr(doc, key, value)
    return doc


