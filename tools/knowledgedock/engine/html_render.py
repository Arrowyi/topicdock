# ===================== knowledgedock L7: 安全纯 Python Markdown 子集渲染与 Mermaid flowchart 编译器（D4/C5） =====================
# 默认转义所有源文本（无裸 <script>/<iframe>/内联事件处理器）；URL 协议白名单
# (`http`/`https`/`mailto`/`#`/相对路径)，阻断 `javascript:`/`data:`；SVG 标签
# 文本全部 XML 转义。Mermaid `flowchart LR|TD` 子集编成原生 HTML+SVG（含可点击
# `[[slug]]` 节点）；不支持的方言/特性干净降级为带样式的 <pre> 代码块。

import html  # 标准库 HTML 转义

_KD_HTML_CALLOUT_CLASS = {"卡点": "pitfall", "补充": "supplement", "边界": "boundary"}
_KD_HTML_ALLOWED_SCHEMES = frozenset(("http", "https", "mailto"))
_KD_HTML_SCHEME_RE = re.compile(r"^([a-z][a-z0-9+.\-]*):")
_KD_HTML_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_KD_HTML_SPACE_CTRL_RE = re.compile(r"[\x00-\x20\x7f]+")


def kd_escape_html(text) -> str:
    """HTML/XML 文本与属性转义（默认安全：所有源内容必经此函数）。"""
    return html.escape(str(text), quote=True)


def kd_anchor_slug(text) -> str:
    """标题 → 确定性锚点（小写字母/数字/汉字保留，空白与 - _ 归一为 -）。"""
    out = []
    prev_dash = False
    for ch in str(text).strip().lower():
        if ch.isalnum():
            out.append(ch)
            prev_dash = False
        elif ch in " \t\r\n-_":
            if out and not prev_dash:
                out.append("-")
                prev_dash = True
    slug = "".join(out).strip("-")
    return slug or "section"


def _kd_unique_anchor(text: str, ctx: dict) -> str:
    base = str(ctx.get("anchor_prefix", "")) + kd_anchor_slug(text)
    used = ctx.setdefault("used_anchors", set())
    candidate = base
    index = 2
    while candidate in used:
        candidate = f"{base}-{index}"
        index += 1
    used.add(candidate)
    return candidate


def _kd_safe_url(raw):
    """URL 协议白名单校验：允许 http/https/mailto/#/相对路径；其余（含
    javascript:/data:/vbscript:/协议相对 //）返回 None。"""
    url = str(raw or "").strip()
    if not url:
        return None
    if _KD_HTML_CTRL_RE.search(url):
        return None
    if url.startswith("#"):
        return url
    if url.startswith("//") or url.startswith("\\\\"):
        return None
    probe = _KD_HTML_SPACE_CTRL_RE.sub("", url).lower()
    match = _KD_HTML_SCHEME_RE.match(probe)
    if match is not None:
        if match.group(1) not in _KD_HTML_ALLOWED_SCHEMES:
            return None
    return url


def _kd_asset_relpath_ok(relpath: str) -> bool:
    """相对资产路径合法（非空、无反斜杠/绝对、无 . / .. 段）。"""
    if not relpath or "\\" in relpath or relpath.startswith("/"):
        return False
    parts = relpath.split("/")
    return all(part not in ("", ".", "..") for part in parts)


def _kd_rewrite_url(url: str, ctx: dict) -> str:
    """相对 `assets/<slug>/...` → 站点镜像相对路径 `<page_prefix>assets/media/<slug>/...`。"""
    if url.startswith("assets/"):
        rest = url[len("assets/"):]
        if _kd_asset_relpath_ok(rest) and _kd_asset_relpath_ok(url):
            return ctx.get("prefix", "") + "assets/media/" + rest
    return url


def _kd_md_target(inner: str) -> str:
    inner = (inner or "").strip()
    if not inner:
        return ""
    if inner.startswith("<") and ">" in inner:
        return inner[1:inner.index(">")].strip()
    return inner.split()[0]


def _kd_wikilink_parts(inner: str):
    """拆 `[[slug(#heading)(|text)]]` 内层文本 → (target, heading, display)。"""
    display = ""
    if "|" in inner:
        inner, display = inner.split("|", 1)
    heading = ""
    if "#" in inner:
        inner, heading = inner.split("#", 1)
    return inner.strip(), heading.strip(), display.strip()


def _kd_render_wikilink(raw: str, ctx: dict) -> str:
    """`[[slug]]` / `[[slug|text]]` / `[[slug#heading|text]]` → 站内 HTML 链接。"""
    inner = raw[2:-2]
    target, heading, display = _kd_wikilink_parts(inner)
    if not KD_SLUG_RE.fullmatch(target):
        return kd_escape_html(raw)
    shown = display if display else target
    aliases = ctx.get("aliases") or {}
    resolved = aliases.get(target, target)
    known = ctx.get("known") or set()
    anchor = ""
    if heading:
        anchor = "#" + kd_anchor_slug(heading)
    if resolved in known:
        href = ctx.get("prefix", "") + "docs/" + resolved + ".html" + anchor
        return (
            '<a class="kd-link" href="'
            + kd_escape_html(href)
            + '">'
            + kd_escape_html(shown)
            + "</a>"
        )
    return (
        '<span class="kd-dangling" title="'
        + kd_escape_html("未解析链接: " + target)
        + '">'
        + kd_escape_html(shown)
        + "</span>"
    )


def _kd_render_image(raw: str, ctx: dict) -> str:
    alt = ""
    inner = ""
    if raw.startswith("!["):
        split_at = raw.find("](")
        if split_at > 0:
            alt = raw[2:split_at]
            inner = raw[split_at + 2:-1]
    url = _kd_safe_url(_kd_md_target(inner))
    if url is None:
        return kd_escape_html(alt or "[image]")
    url = _kd_rewrite_url(url, ctx)
    return (
        '<img class="kd-image" src="'
        + kd_escape_html(url)
        + '" alt="'
        + kd_escape_html(alt)
        + '" loading="lazy">'
    )


def _kd_render_inline_link(raw: str, ctx: dict) -> str:
    split_at = raw.find("](")
    if split_at < 0:
        return kd_escape_html(raw)
    label = raw[1:split_at]
    inner = raw[split_at + 2:-1]
    url = _kd_safe_url(_kd_md_target(inner))
    if url is None:
        return (
            '<span class="kd-blocked-url" title="'
            + kd_escape_html("协议不在白名单")
            + '">'
            + kd_escape_html(label)
            + "</span>"
        )
    url = _kd_rewrite_url(url, ctx)
    return (
        '<a class="kd-ext-link" href="'
        + kd_escape_html(url)
        + '">'
        + kd_escape_html(label)
        + "</a>"
    )


_KD_INLINE_TOKEN_RE = re.compile(
    r"\[\[[^\[\]]+?\]\]|!\[[^\]]*\]\([^)]*\)|\[[^\]]+\]\([^)]*\)"
)


def _kd_render_inline_plain(text: str) -> str:
    escaped = kd_escape_html(text)
    escaped = re.sub(r"\*\*([^*\n]+)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"~~([^~\n]+)~~", r"<del>\1</del>", escaped)
    return escaped


def _kd_render_inline(text: str, ctx: dict) -> str:
    """行内 Markdown 子集：行内代码（保留原文转义）、WikiLink、图片、链接、粗体。"""
    out = []
    for segment, is_code in _kd_split_inline_code(text):
        if is_code:
            run = len(segment) - len(segment.lstrip("`"))
            content = segment[run:-run] if len(segment) >= 2 * run else segment
            out.append("<code>" + kd_escape_html(content) + "</code>")
            continue
        pos = 0
        for match in _KD_INLINE_TOKEN_RE.finditer(segment):
            if match.start() > pos:
                out.append(_kd_render_inline_plain(segment[pos:match.start()]))
            token = match.group(0)
            if token.startswith("[["):
                out.append(_kd_render_wikilink(token, ctx))
            elif token.startswith("!["):
                out.append(_kd_render_image(token, ctx))
            else:
                out.append(_kd_render_inline_link(token, ctx))
            pos = match.end()
        if pos < len(segment):
            out.append(_kd_render_inline_plain(segment[pos:]))
    return "".join(out)


# ---- Mermaid `flowchart LR|TD` 子集 → 原生 HTML+SVG ----

_KD_MERMAID_HEADER_RE = re.compile(
    r"^(?:flowchart|graph)\s+(LR|TD)\s*;?\s*$", re.IGNORECASE
)
_KD_MERMAID_NODE_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]*")
_KD_MERMAID_ARROW_RE = re.compile(
    r"\s*(-->|-\.->|==>)(?:\s*\|([^|]*)\|)?\s*"
)
_KD_MERMAID_EDGE_STYLE = {"-->": "solid", "-.->": "dotted", "==>": "thick"}


def _kd_mermaid_label_text(label: str, ctx: dict):
    """标签剥离 `[[slug]]` 标记后的纯文本 + 首个合法 WikiLink 目标（可点击）。"""
    display_parts = []
    link_target = None
    pos = 0
    for match in re.finditer(r"\[\[[^\[\]]+?\]\]", label):
        display_parts.append(label[pos:match.start()])
        inner = match.group(0)[2:-2]
        target, heading, display = _kd_wikilink_parts(inner)
        display_parts.append(display or target)
        if link_target is None and KD_SLUG_RE.fullmatch(target):
            link_target = (target, heading)
        pos = match.end()
    display_parts.append(label[pos:])
    return "".join(display_parts).strip(), link_target


def _kd_mermaid_parse_node(chunk: str):
    """解析单个节点块 `id` / `id[Label]` / `id(Label)` / `id{Label}` / `id([Label])`。"""
    chunk = chunk.strip()
    if not chunk:
        return None
    match = _KD_MERMAID_NODE_ID_RE.match(chunk)
    if match is None:
        return None
    node_id = match.group(0)
    rest = chunk[match.end():].strip()
    shape = "rect"
    label = node_id
    if rest:
        if rest.startswith("[(") and rest.endswith(")]") and len(rest) >= 4:
            shape, label = "round", rest[2:-2]
        elif rest.startswith("[") and rest.endswith("]") and len(rest) >= 2:
            shape, label = "rect", rest[1:-1]
        elif rest.startswith("(") and rest.endswith(")") and len(rest) >= 2:
            shape, label = "round", rest[1:-1]
        elif rest.startswith("{") and rest.endswith("}") and len(rest) >= 2:
            shape, label = "diamond", rest[1:-1]
        else:
            return None
    label = label.strip()
    if len(label) >= 2 and label[0] == label[-1] == '"':
        label = label[1:-1]
    if not label:
        label = node_id
    return node_id, shape, label


def _kd_mermaid_text_units(text: str) -> int:
    units = 0
    for ch in text:
        units += 2 if ord(ch) > 0x2E7F else 1
    return units


def _kd_mermaid_parse(lines):
    """解析 flowchart 子集；任何不支持语法返回 None（调用方降级为代码块）。"""
    statements = []
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("%%"):
            continue
        for statement in line.split(";"):
            statement = statement.strip()
            if statement:
                statements.append(statement)
    if not statements:
        return None
    header = _KD_MERMAID_HEADER_RE.match(statements[0])
    if header is None:
        return None
    direction = header.group(1).upper()
    nodes = {}
    node_order = []
    edges = []
    groups = []
    group_stack = []

    def register(node_id, shape, label, mention_group=True):
        if node_id not in nodes:
            nodes[node_id] = {
                "shape": shape,
                "label": label,
                "index": len(node_order),
                "groups": [],
            }
            node_order.append(node_id)
        elif shape != "rect" or label != node_id:
            nodes[node_id]["shape"] = shape
            nodes[node_id]["label"] = label
        if mention_group and group_stack:
            current = group_stack[-1]
            if node_id not in current["nodes"]:
                current["nodes"].append(node_id)
            if current["id"] not in nodes[node_id]["groups"]:
                nodes[node_id]["groups"].append(current["id"])

    def parse_chain(statement):
        arrow_iter = list(_KD_MERMAID_ARROW_RE.finditer(statement))
        chunks = []
        links = []
        cursor = 0
        for match in arrow_iter:
            chunks.append(statement[cursor:match.start()])
            links.append((match.group(1), (match.group(2) or "").strip()))
            cursor = match.end()
        chunks.append(statement[cursor:])
        if len(chunks) == 1:
            return [chunks[0]], []
        if any(not chunk.strip() for chunk in chunks):
            return None, None
        return chunks, links

    for statement in statements[1:]:
        lowered = statement.lower()
        if lowered.startswith("subgraph"):
            rest = statement[len("subgraph"):].strip()
            group_id = rest
            title = rest
            if "[" in rest and rest.endswith("]"):
                group_id, title = rest[:rest.index("[")].strip(), rest[rest.index("[") + 1:-1].strip()
            if not group_id:
                return None
            group = {"id": group_id, "title": title or group_id, "nodes": []}
            groups.append(group)
            group_stack.append(group)
            continue
        if lowered == "end":
            if not group_stack:
                return None
            group_stack.pop()
            continue
        if lowered.startswith("direction "):
            continue
        if lowered.startswith(("classdef ", "class ", "click ", "linkstyle ", "style ")):
            return None
        chunks, links = parse_chain(statement)
        if chunks is None:
            return None
        parsed_nodes = []
        for chunk in chunks:
            parsed = _kd_mermaid_parse_node(chunk)
            if parsed is None:
                return None
            parsed_nodes.append(parsed)
        for node_id, shape, label in parsed_nodes:
            register(node_id, shape, label)
        for index, (arrow, label) in enumerate(links):
            src = parsed_nodes[index][0]
            dst = parsed_nodes[index + 1][0]
            edges.append((src, dst, _KD_MERMAID_EDGE_STYLE[arrow], label))
    if group_stack or not node_order:
        return None
    return {
        "direction": direction,
        "nodes": nodes,
        "node_order": node_order,
        "edges": edges,
        "groups": groups,
    }


def _kd_mermaid_ranks(graph):
    """BFS 分层：从（声明序）根节点出发按最短跳数定 rank；剩余环按声明序补根。"""
    successor = {node_id: [] for node_id in graph["node_order"]}
    indegree = {node_id: 0 for node_id in graph["node_order"]}
    for src, dst, _style, _label in graph["edges"]:
        successor[src].append(dst)
        indegree[dst] += 1
    rank = {}
    roots = [node_id for node_id in graph["node_order"] if indegree[node_id] == 0]
    if not roots:
        roots = [graph["node_order"][0]]
    queue = []
    for root in roots:
        rank[root] = 0
        queue.append(root)
    head = 0
    while head < len(queue):
        current = queue[head]
        head += 1
        for nxt in successor[current]:
            if nxt not in rank:
                rank[nxt] = rank[current] + 1
                queue.append(nxt)
    for node_id in graph["node_order"]:
        if node_id in rank:
            continue
        rank[node_id] = 0
        queue = [node_id]
        head = 0
        while head < len(queue):
            current = queue[head]
            head += 1
            for nxt in successor[current]:
                if nxt not in rank:
                    rank[nxt] = rank[current] + 1
                    queue.append(nxt)
    return rank


def _kd_render_mermaid(lines, ctx: dict):
    """编译 Mermaid flowchart 子集为原生 HTML+SVG；不支持/解析失败返回 None。"""
    graph = _kd_mermaid_parse(lines)
    if graph is None:
        return None
    nodes = graph["nodes"]
    node_order = graph["node_order"]
    direction = graph["direction"]
    rank = _kd_mermaid_ranks(graph)
    ranks = {}
    for node_id in node_order:
        ranks.setdefault(rank[node_id], []).append(node_id)
    labels = {}
    link_targets = {}
    sizes = {}
    for node_id in node_order:
        display, link_target = _kd_mermaid_label_text(nodes[node_id]["label"], ctx)
        labels[node_id] = display
        link_targets[node_id] = link_target
        shape = nodes[node_id]["shape"]
        width = max(76, 24 + _kd_mermaid_text_units(display) * 7)
        if len(display) > 18:
            width = min(width, 260)
        height = 34 if shape != "diamond" else 46
        sizes[node_id] = (width, height)
    rank_ids = sorted(ranks)
    boxes = {}
    margin = 20
    gap = 46
    if direction == "LR":
        column_widths = {}
        for rank_value in rank_ids:
            column_widths[rank_value] = max(sizes[n][0] for n in ranks[rank_value])
        col_x = {}
        cursor = margin
        for rank_value in rank_ids:
            col_x[rank_value] = cursor
            cursor += column_widths[rank_value] + gap
        total_width = cursor - gap + margin
        max_rows = max(len(ranks[r]) for r in rank_ids)
        row_height = max(sizes[n][1] for n in node_order) + 26
        total_height = margin * 2 + max_rows * row_height - 26
        for rank_value in rank_ids:
            for row_index, node_id in enumerate(ranks[rank_value]):
                width, height = sizes[node_id]
                x = col_x[rank_value] + (column_widths[rank_value] - width) / 2.0
                y = margin + row_index * row_height + (row_height - 26 - height) / 2.0
                boxes[node_id] = (x, y, width, height)
    else:
        row_heights = {}
        for rank_value in rank_ids:
            row_heights[rank_value] = max(sizes[n][1] for n in ranks[rank_value])
        row_y = {}
        cursor = margin
        for rank_value in rank_ids:
            row_y[rank_value] = cursor
            cursor += row_heights[rank_value] + gap
        total_height = cursor - gap + margin
        max_cols = max(len(ranks[r]) for r in rank_ids)
        col_width = max(sizes[n][0] for n in node_order) + 34
        total_width = margin * 2 + max_cols * col_width - 34
        for rank_value in rank_ids:
            for col_index, node_id in enumerate(ranks[rank_value]):
                width, height = sizes[node_id]
                x = margin + col_index * col_width + (col_width - 34 - width) / 2.0
                y = row_y[rank_value] + (row_heights[rank_value] - height) / 2.0
                boxes[node_id] = (x, y, width, height)
    total_width = max(120.0, float(int(round(total_width))))
    total_height = max(80.0, float(int(round(total_height))))
    seq = ctx.get("mermaid_seq", 0) + 1
    ctx["mermaid_seq"] = seq
    marker_id = f"kd-arrow-{seq}"
    parts = [
        '<figure class="kd-mermaid">',
        f'<svg xmlns="http://www.w3.org/2000/svg" class="kd-mermaid-svg" role="img" '
        f'aria-label="{kd_escape_html("Mermaid flowchart")}" '
        f'width="{int(total_width)}" height="{int(total_height)}" '
        f'viewBox="0 0 {int(total_width)} {int(total_height)}">',
        "<defs>",
        f'<marker id="{marker_id}" viewBox="0 0 10 10" refX="8" refY="5" '
        'markerWidth="7" markerHeight="7" orient="auto">'
        '<path d="M 0 0 L 10 5 L 0 10 z" fill="#57606a"></path></marker>',
        "</defs>",
    ]
    for group in graph["groups"]:
        member_boxes = [boxes[n] for n in group["nodes"] if n in boxes]
        if not member_boxes:
            continue
        min_x = min(b[0] for b in member_boxes) - 12
        min_y = min(b[1] for b in member_boxes) - 16
        max_x = max(b[0] + b[2] for b in member_boxes) + 12
        max_y = max(b[1] + b[3] for b in member_boxes) + 12
        parts.append(
            f'<rect class="kd-mermaid-cluster" x="{min_x:.1f}" y="{min_y:.1f}" '
            f'width="{max_x - min_x:.1f}" height="{max_y - min_y:.1f}" rx="10" '
            'fill="none" stroke="#57606a" stroke-width="1.2" stroke-dasharray="5 3"></rect>'
        )
        parts.append(
            f'<text class="kd-mermaid-cluster-label" x="{min_x + 6:.1f}" '
            f'y="{min_y + 12:.1f}" font-size="12" fill="#57606a">'
            + kd_escape_html(group["title"])
            + "</text>"
        )
    for src, dst, style, edge_label in graph["edges"]:
        if src not in boxes or dst not in boxes:
            continue
        sx, sy, sw, sh = boxes[src]
        dx, dy, dw, dh = boxes[dst]
        if direction == "LR":
            if dx + dw / 2.0 >= sx + sw / 2.0:
                x1, y1 = sx + sw, sy + sh / 2.0
                x2, y2 = dx, dy + dh / 2.0
            else:
                x1, y1 = sx, sy + sh / 2.0
                x2, y2 = dx + dw, dy + dh / 2.0
            cx = (x1 + x2) / 2.0
            path = (
                f"M {x1:.1f} {y1:.1f} C {cx:.1f} {y1:.1f}, "
                f"{cx:.1f} {y2:.1f}, {x2:.1f} {y2:.1f}"
            )
        else:
            if dy + dh / 2.0 >= sy + sh / 2.0:
                x1, y1 = sx + sw / 2.0, sy + sh
                x2, y2 = dx + dw / 2.0, dy
            else:
                x1, y1 = sx + sw / 2.0, sy
                x2, y2 = dx + dw / 2.0, dy + dh
            cy = (y1 + y2) / 2.0
            path = (
                f"M {x1:.1f} {y1:.1f} C {x1:.1f} {cy:.1f}, "
                f"{x2:.1f} {cy:.1f}, {x2:.1f} {y2:.1f}"
            )
        extra = ""
        if style == "dotted":
            extra = ' stroke-dasharray="4 3"'
        width = "2.6" if style == "thick" else "1.5"
        parts.append(
            f'<path class="kd-mermaid-edge" d="{path}" fill="none" '
            f'stroke="#57606a" stroke-width="{width}"{extra} '
            f'marker-end="url(#{marker_id})"></path>'
        )
        if edge_label:
            mid_x = (x1 + x2) / 2.0
            mid_y = (y1 + y2) / 2.0 - 6
            parts.append(
                f'<text class="kd-mermaid-edge-label" x="{mid_x:.1f}" '
                f'y="{mid_y:.1f}" text-anchor="middle" font-size="11" '
                f'fill="#57606a">{kd_escape_html(edge_label)}</text>'
            )
    for node_id in node_order:
        x, y, width, height = boxes[node_id]
        cx, cy = x + width / 2.0, y + height / 2.0
        shape = nodes[node_id]["shape"]
        inner = []
        if shape == "diamond":
            points = (
                f"{cx:.1f},{y:.1f} {x + width:.1f},{cy:.1f} "
                f"{cx:.1f},{y + height:.1f} {x:.1f},{cy:.1f}"
            )
            inner.append(
                f'<polygon class="kd-mermaid-shape" points="{points}" '
                'fill="#f6f8fa" stroke="#57606a" stroke-width="1.5"></polygon>'
            )
        else:
            radius = height / 2.0 if shape == "round" else 6
            inner.append(
                f'<rect class="kd-mermaid-shape" x="{x:.1f}" y="{y:.1f}" '
                f'width="{width:.1f}" height="{height:.1f}" rx="{radius:.1f}" '
                'fill="#f6f8fa" stroke="#57606a" stroke-width="1.5"></rect>'
            )
        inner.append(
            f'<text class="kd-mermaid-label" x="{cx:.1f}" y="{cy:.1f}" '
            'text-anchor="middle" dominant-baseline="middle" font-size="13" '
            'fill="#1f2328">'
            + kd_escape_html(labels[node_id])
            + "</text>"
        )
        link_target = link_targets[node_id]
        if link_target is not None:
            target, heading = link_target
            aliases = ctx.get("aliases") or {}
            resolved = aliases.get(target, target)
            href = ctx.get("prefix", "") + "docs/" + resolved + ".html"
            if heading:
                href += "#" + kd_anchor_slug(heading)
            parts.append(
                '<a class="kd-mermaid-link" href="'
                + kd_escape_html(href)
                + '">'
                + "".join(inner)
                + "</a>"
            )
        else:
            parts.append('<g class="kd-mermaid-node">' + "".join(inner) + "</g>")
    parts.append("</svg>")
    parts.append("</figure>")
    return "\n".join(parts)


def _kd_mermaid_fallback_html(raw_lines) -> str:
    code = "\n".join(raw_lines)
    return (
        '<pre class="kd-code kd-mermaid-fallback"><code class="language-mermaid">'
        + kd_escape_html(code)
        + "</code></pre>"
    )


# ---- 块级 Markdown 子集渲染 ----

_KD_HTML_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$")
_KD_HTML_HR_RE = re.compile(
    r"^ {0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$"
)
_KD_HTML_LIST_RE = re.compile(r"^( {0,3})([-+*]|\d{1,9}[.)])[ \t]+(.*)$")
_KD_HTML_QUOTE_RE = re.compile(r"^ {0,3}> ?")
_KD_HTML_CALLOUT_RE = re.compile(r"^\[!(卡点|补充|边界)\][ \t]*(.*)$")
_KD_HTML_TABLE_SEP_RE = re.compile(
    r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$"
)


def _kd_split_table_row(line: str) -> list:
    text = line.strip()
    if text.startswith("|"):
        text = text[1:]
    if text.endswith("|"):
        text = text[:-1]
    return [cell.strip() for cell in text.split("|")]


def _kd_parse_table(lines, start):
    header_line = lines[start]
    separator_line = lines[start + 1]
    if "|" not in header_line or _KD_HTML_TABLE_SEP_RE.match(separator_line) is None:
        return None
    header_cells = _kd_split_table_row(header_line)
    if not header_cells or len(header_cells) != len(_kd_split_table_row(separator_line)):
        return None
    rows = []
    index = start + 2
    while index < len(lines):
        line = lines[index]
        if not line.strip() or "|" not in line:
            break
        cells = _kd_split_table_row(line)
        if len(cells) != len(header_cells):
            break
        rows.append(cells)
        index += 1
    return header_cells, rows, index


def _kd_parse_blocks(lines) -> list:
    """把行序列按块结构聚合（渲染器与资产提取共用的唯一聚合实现）。"""
    nodes = []
    index = 0
    total = len(lines)
    while index < total:
        line = lines[index]
        if not line.strip():
            index += 1
            continue
        opener = _capture_fence_open(line)
        if opener is not None:
            fence_char, run_len = opener
            info = line.lstrip(" ")[run_len:].strip()
            content = []
            index += 1
            while index < total:
                if _capture_fence_closer_run(lines[index], fence_char) >= run_len:
                    index += 1
                    break
                content.append(lines[index])
                index += 1
            nodes.append(("fence", info, content))
            continue
        heading = _KD_HTML_HEADING_RE.match(line)
        if heading is not None:
            nodes.append(
                ("heading", len(heading.group(1)), heading.group(2).strip())
            )
            index += 1
            continue
        if _KD_HTML_HR_RE.match(line):
            nodes.append(("hr",))
            index += 1
            continue
        if _KD_HTML_QUOTE_RE.match(line):
            quote_lines = []
            while index < total and _KD_HTML_QUOTE_RE.match(lines[index]):
                quote_lines.append(_KD_HTML_QUOTE_RE.sub("", lines[index], count=1))
                index += 1
            first_non_empty = 0
            while (
                first_non_empty < len(quote_lines)
                and not quote_lines[first_non_empty].strip()
            ):
                first_non_empty += 1
            callout_match = (
                _KD_HTML_CALLOUT_RE.match(quote_lines[first_non_empty].strip())
                if first_non_empty < len(quote_lines)
                else None
            )
            if callout_match is not None:
                kind = callout_match.group(1)
                first_rest = callout_match.group(2).strip()
                body_lines = (
                    [first_rest] if first_rest else []
                ) + quote_lines[first_non_empty + 1:]
                nodes.append(("callout", kind, _kd_parse_blocks(body_lines)))
            else:
                nodes.append(("quote", _kd_parse_blocks(quote_lines)))
            continue
        list_match = _KD_HTML_LIST_RE.match(line)
        if list_match is not None:
            ordered = list_match.group(2)[0].isdigit()
            items = []
            while index < total:
                current = lines[index]
                match = _KD_HTML_LIST_RE.match(current)
                if match is not None:
                    if match.group(2)[0].isdigit() != ordered:
                        break
                    items.append([match.group(3)])
                    index += 1
                    continue
                if not current.strip():
                    break
                if _KD_HTML_HEADING_RE.match(current) or _capture_fence_open(current):
                    break
                items[-1].append(current.strip())
                index += 1
            nodes.append(
                (
                    "list",
                    ordered,
                    ["\n".join(item_lines) for item_lines in items],
                )
            )
            continue
        if (
            "|" in line
            and index + 1 < total
            and _KD_HTML_TABLE_SEP_RE.match(lines[index + 1]) is not None
        ):
            table = _kd_parse_table(lines, index)
            if table is not None:
                header_cells, rows, next_index = table
                nodes.append(("table", header_cells, rows))
                index = next_index
                continue
        paragraph = [line]
        index += 1
        while index < total:
            current = lines[index]
            if not current.strip():
                break
            if (
                _capture_fence_open(current)
                or _KD_HTML_HEADING_RE.match(current)
                or _KD_HTML_HR_RE.match(current)
                or _KD_HTML_QUOTE_RE.match(current)
                or _KD_HTML_LIST_RE.match(current)
            ):
                break
            if (
                "|" in current
                and index + 1 < total
                and _KD_HTML_TABLE_SEP_RE.match(lines[index + 1])
            ):
                break
            paragraph.append(current)
            index += 1
        nodes.append(("paragraph", "\n".join(paragraph)))
    return nodes


def _kd_render_block_node(node, ctx: dict) -> str:
    kind = node[0]
    if kind == "fence":
        info, content = node[1], node[2]
        if info.lower().startswith("mermaid"):
            rendered = _kd_render_mermaid(content, ctx)
            if rendered is not None:
                return rendered
            return _kd_mermaid_fallback_html(content)
        lang = info.split()[0] if info else ""
        cls = ' class="language-' + kd_escape_html(lang) + '"' if lang else ""
        return (
            '<pre class="kd-code"><code'
            + cls
            + ">"
            + kd_escape_html("\n".join(content))
            + "</code></pre>"
        )
    if kind == "heading":
        level, text = node[1], node[2]
        anchor = _kd_unique_anchor(text, ctx)
        return (
            f'<h{level} id="{kd_escape_html(anchor)}">'
            + _kd_render_inline(text, ctx)
            + f"</h{level}>"
        )
    if kind == "hr":
        return "<hr>"
    if kind == "callout":
        callout_kind, children = node[1], node[2]
        cls = _KD_HTML_CALLOUT_CLASS[callout_kind]
        return (
            f'<div class="kd-callout kd-callout-{cls}" data-callout="{kd_escape_html(callout_kind)}">'
            f'<div class="kd-callout-title">[!{kd_escape_html(callout_kind)}]</div>'
            '<div class="kd-callout-body">'
            + _kd_render_nodes(children, ctx)
            + "</div></div>"
        )
    if kind == "quote":
        return (
            "<blockquote class=\"kd-quote\">"
            + _kd_render_nodes(node[1], ctx)
            + "</blockquote>"
        )
    if kind == "list":
        ordered, items = node[1], node[2]
        tag = "ol" if ordered else "ul"
        out = [f'<{tag} class="kd-list">']
        for item_text in items:
            out.append("<li>" + _kd_render_inline(item_text, ctx) + "</li>")
        out.append(f"</{tag}>")
        return "\n".join(out)
    if kind == "table":
        header_cells, rows = node[1], node[2]
        out = ['<table class="kd-table"><thead><tr>']
        for cell in header_cells:
            out.append("<th>" + _kd_render_inline(cell, ctx) + "</th>")
        out.append("</tr></thead><tbody>")
        for row in rows:
            out.append("<tr>")
            for cell in row:
                out.append("<td>" + _kd_render_inline(cell, ctx) + "</td>")
            out.append("</tr>")
        out.append("</tbody></table>")
        return "".join(out)
    return "<p>" + _kd_render_inline(node[1], ctx) + "</p>"


def _kd_render_nodes(nodes, ctx: dict) -> str:
    return "\n".join(_kd_render_block_node(node, ctx) for node in nodes)


def _kd_render_blocks(lines, ctx: dict) -> str:
    return _kd_render_nodes(_kd_parse_blocks(lines), ctx)


def _kd_iter_inline_texts(nodes):
    """按渲染顺序产出所有交给 `_kd_render_inline` 的聚合文本（提取共用）。"""
    for node in nodes:
        kind = node[0]
        if kind in ("heading", "paragraph"):
            yield node[-1]
        elif kind == "list":
            for item_text in node[2]:
                yield item_text
        elif kind == "table":
            for cell in node[1]:
                yield cell
            for row in node[2]:
                for cell in row:
                    yield cell
        elif kind in ("callout", "quote"):
            yield from _kd_iter_inline_texts(node[-1])


def kd_render_markdown(
    text,
    *,
    page_prefix: str = "../",
    known_slugs=(),
    slug_aliases=None,
    anchor_prefix: str = "",
    used_anchors=None,
) -> str:
    """渲染 Markdown 子集为安全 HTML 片段（默认转义；WikiLink 站内解析）。

    `anchor_prefix` 为标题锚点 ID 命名空间前缀（如 `cap-1-`）。默认每次调用
    新建独立 `used_anchors` 集合；调用方也可经 `used_anchors` 传入共享集合，
    使同一逻辑区块（如一条待整理素材的 Core/Examples/Confusion 三段渲染）
    跨多次调用保持锚点唯一（首次 plain slug，重复追加 `-2`/`-3`…）。
    """
    ctx = {
        "prefix": page_prefix,
        "known": set(known_slugs or ()),
        "aliases": dict(slug_aliases or {}),
        "used_anchors": used_anchors if used_anchors is not None else set(),
        "anchor_prefix": str(anchor_prefix or ""),
    }
    return _kd_render_blocks(str(text or "").split("\n"), ctx)


def kd_extract_asset_refs(body: str) -> list:
    """提取 Markdown 正文实际进入渲染的 `assets/...` 相对目的地（去重排序）。

    与 `kd_render_markdown()` 共用同一块聚合实现（`_kd_parse_blocks` 的段落/
    列表项跨行合并、表格单元格、引用块/callout 递归；围栏代码块整块跳过）与
    行内切分（`_kd_split_inline_code` 跨行代码跨度），因此提取集合与渲染器
    实际会生成镜像 URL 的集合一致；URL 接受逻辑共用 `_kd_md_target` /
    `_kd_safe_url` / `_kd_asset_relpath_ok`（支持 `<...>` 角括号与 Unicode/
    空格文件名）。
    """
    nodes = _kd_parse_blocks(str(body or "").split("\n"))
    refs = set()
    for text in _kd_iter_inline_texts(nodes):
        for segment, is_code in _kd_split_inline_code(text):
            if is_code:
                continue
            for match in _KD_INLINE_TOKEN_RE.finditer(segment):
                token = match.group(0)
                split_at = token.find("](")
                if split_at < 0:
                    continue
                url = _kd_md_target(token[split_at + 2:-1])
                if _kd_safe_url(url) is None:
                    continue
                if not url.startswith("assets/"):
                    continue
                rest = url[len("assets/"):]
                if _kd_asset_relpath_ok(url) and _kd_asset_relpath_ok(rest):
                    refs.add(url)
    return sorted(refs)
