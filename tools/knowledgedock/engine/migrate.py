# ===================== knowledgedock L4.5: 旧版迁移、再平衡规划与 doctor --fix-rebind（C6 / D5） =====================
# `knowledgedock migrate-topicdock` 只读读取旧版 `~/.topicdock/knowledge/*.md`（账本缩进
# 语法，见 legacy-topicdock-format 契约），映射为原生标准 Markdown 文档与
# 确定性书籍；覆盖核对（frontmatter 等价 + 正文/章节/例证文本全覆盖）全部
# 通过后才经 `kd_apply_with_guards` 一次受保护写入。R1–R4 再平衡规划函数只
# 产出建议变更集（不注册新命令、不写盘）。`doctor --fix-rebind` 为守卫优先
# 多文件变更（plan_token + pending/committed undo），按 `target_k_uid` 唯一
# 匹配把孤儿 capture 重绑到 `captures/<new_slug>/`。

KD_MIGRATE_OP = "migrate_topicdock"
KD_FIX_REBIND_OP = "doctor_fix_rebind"

_KD_LEGACY_SECTION_RE = re.compile(
    r"^### \[([A-Za-z0-9_]+)\] \(role=([A-Za-z0-9_-]+)\) (.*)$"
)
_KD_LEGACY_EXAMPLE_RE = re.compile(r"^- 典型例证 (\d+): (.*)$")
_KD_LEGACY_RELATION_RE = re.compile(
    r"^- \[([a-z0-9_]+)\] (\S+) \(([0-9a-f]{32})\)(?: — (.*))?$"
)
_KD_LEGACY_ORIGIN_RE = re.compile(r"^- (\S+) \(([0-9a-f]{32})\)(?: — (.*))?$")
_KD_NON_SLUG_RE = re.compile(r"[^a-z0-9]+")
_KD_STD_SECTION_HEADING_RE = re.compile(r"^##[ \t]+(.+?)[ \t]*$")

_KD_LEGACY_LIVE_TOMBSTONE_NAME = ".topicdock-tombstone-pending.json"
_KD_LEGACY_LIVE_AMEND_NAME = ".topicdock-amend-pending.json"
_KD_LEGACY_RELOCATED_RE = re.compile(
    r"^\.topicdock-(?:tombstone|amend)-pending-legacy(?:-[0-9]+)?\.json$"
)
_KD_LEGACY_KNOWLEDGE_PREFIXES = ("knowledge/", "k_revs/")

_KD_LEGACY_FRONTMATTER_KEYS = (
    "schema_version",
    "k_uid",
    "k_slug",
    "rev_seq",
    "title",
    "domain",
    "aliases",
    "valid_for",
    "head_rev_oid",
    "parent_oids",
    "ancestor_oids",
    "absorbed_uids",
    "sec_last_rev",
    "updated_at",
    "last_actor",
    "last_model",
)
_KD_KD_FRONTMATTER_KEYS = frozenset(KD_DOC_CORE_KEYS) | frozenset(
    KD_DOC_OPTIONAL_KEYS
)

KD_REBALANCE_SECTION_FUSE_CHARS = 300
KD_REBALANCE_CLUSTER_MIN = 3
KD_REBALANCE_OVERLAP_THRESHOLD = 0.5


# ---- 旧版 knowledge/<k_slug>.md 只读解析（账本缩进语法） ----


def _kd_legacy_text_value(raw: dict, key: str, default: str = "") -> str:
    """旧版 frontmatter 文本键：双引号值按 JSON 解码，其余原样。"""
    value = raw.get(key)
    if value is None or value == "":
        return default
    if value.startswith('"'):
        try:
            parsed = json.loads(value)
        except ValueError:
            raise KdInvalidInputError(f"旧版 frontmatter {key} JSON 非法")
        if not isinstance(parsed, str):
            raise KdInvalidInputError(f"旧版 frontmatter {key} 必须是字符串")
        return parsed
    return value


def _kd_legacy_str_list(raw: dict, key: str, default=None) -> list:
    """旧版 frontmatter JSON 字符串数组键（缺省使用 default）。"""
    value = raw.get(key)
    if value is None or value == "":
        return list(default or [])
    try:
        parsed = json.loads(value)
    except ValueError:
        raise KdInvalidInputError(f"旧版 frontmatter {key} JSON 非法")
    if not isinstance(parsed, list) or any(
        not isinstance(item, str) for item in parsed
    ):
        raise KdInvalidInputError(f"旧版 frontmatter {key} 必须是字符串数组")
    return list(parsed)


def _kd_parse_legacy_sections(lines: list) -> list:
    """解析旧版章节块序列（`### [S1] (role=...) 标题` + 核心洞察/正文/典型例证）。"""
    sections = []
    current = None
    example = None
    body_lines = []
    body_captured = False
    body_active = False

    def flush_body() -> None:
        nonlocal body_lines, body_captured, body_active
        if current is not None and not body_captured:
            current["body"] = "\n".join(body_lines)
            body_captured = True
        body_lines = []
        body_active = False

    for line in lines:
        stripped = line.strip()
        if not stripped:
            if body_active and line.startswith("  "):
                body_lines.append(line[2:])
            continue
        heading = _KD_LEGACY_SECTION_RE.match(stripped)
        if heading is not None:
            flush_body()
            current = {
                "sec_id": heading.group(1),
                "role": heading.group(2),
                "title": heading.group(3),
                "insight": "",
                "body": "",
                "examples": [],
            }
            sections.append(current)
            example = None
            body_lines = []
            body_captured = False
            continue
        if current is None:
            continue
        if stripped.startswith("- 核心洞察: "):
            current["insight"] = stripped[len("- 核心洞察: "):]
            continue
        if line.startswith("- 正文: "):
            body_lines = [line[len("- 正文: "):]]
            body_captured = False
            body_active = True
            continue
        example_match = _KD_LEGACY_EXAMPLE_RE.match(stripped)
        if example_match is not None:
            flush_body()
            example = {
                "title": example_match.group(2),
                "scenario": "",
                "takeaway": "",
            }
            current["examples"].append(example)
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
    flush_body()
    return sections


def _kd_parse_legacy_doc_text(text: str, filename_stem: str = "") -> dict:
    """解析旧版 `knowledge/<k_slug>.md` 全文（只读；缺必需结构 → INVALID_INPUT）。"""
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        raise KdInvalidInputError("旧版 knowledge md 必须以 --- frontmatter 开始")
    frontmatter_end = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            frontmatter_end = idx
            break
    if frontmatter_end is None:
        raise KdInvalidInputError("旧版 knowledge frontmatter 未闭合")
    raw = {}
    frontmatter_extra = []
    for line in lines[1:frontmatter_end]:
        if not line.strip():
            continue
        if ": " in line:
            key, _sep, value = line.partition(": ")
        else:
            key, _sep, value = line.partition(":")
        key = key.strip()
        raw[key] = value.strip()
        if key not in _KD_LEGACY_FRONTMATTER_KEYS:
            # 旧版未知键按原始物理行保留（供 knowledgedock raw_blocks 透传）
            frontmatter_extra.append({"key": key, "line": line})

    k_uid = _kd_legacy_text_value(raw, "k_uid")
    if not k_uid.strip():
        raise KdInvalidInputError("旧版 knowledge frontmatter 缺少 k_uid")
    k_slug = str(raw.get("k_slug", "") or "").strip() or filename_stem
    title = _kd_legacy_text_value(raw, "title")
    domain = str(raw.get("domain", "") or "").strip()
    aliases = _kd_legacy_str_list(raw, "aliases")
    valid_for = _kd_legacy_text_value(raw, "valid_for")
    absorbed_uids = _kd_legacy_str_list(raw, "absorbed_uids")
    updated_at = str(raw.get("updated_at", "") or "").strip()

    section_start = None
    section_end = None
    relations_start = None
    for idx in range(frontmatter_end + 1, len(lines)):
        stripped = lines[idx].strip()
        if stripped.startswith("## 2."):
            section_start = idx
        elif stripped.startswith("## 3."):
            section_end = idx
            relations_start = idx

    spine_end = section_start if section_start is not None else len(lines)
    summary = ""
    for line in lines[frontmatter_end + 1:spine_end]:
        stripped = line.strip()
        if stripped.startswith("- 核心定论 (Summary): "):
            summary = stripped[len("- 核心定论 (Summary): "):]

    sections = []
    if section_start is not None:
        stop = section_end if section_end is not None else len(lines)
        sections = _kd_parse_legacy_sections(lines[section_start + 1:stop])

    relations = []
    origin_topics = []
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
                match = _KD_LEGACY_RELATION_RE.match(stripped)
                if match is not None:
                    relations.append({
                        "type": match.group(1),
                        "target_slug": match.group(2),
                        "target_uid": match.group(3),
                        "note": match.group(4) or "",
                    })
            elif subtrack == "origins":
                match = _KD_LEGACY_ORIGIN_RE.match(stripped)
                if match is not None:
                    origin_topics.append({
                        "topic_id": match.group(1),
                        "topic_uid": match.group(2),
                        "summary": match.group(3) or "",
                    })
    return {
        "k_uid": k_uid,
        "k_slug": k_slug,
        "title": title,
        "domain": domain,
        "aliases": aliases,
        "summary": summary,
        "valid_for": valid_for,
        "absorbed_uids": absorbed_uids,
        "updated_at": updated_at,
        "relations": relations,
        "origin_topics": origin_topics,
        "sections": sections,
        "frontmatter_extra": frontmatter_extra,
    }


def _kd_migrate_load_legacy_docs(legacy_dir: Path) -> list:
    """只读加载旧版目录下全部 `*.md`（按文件名序；0 写入）。"""
    legacy_dir = Path(legacy_dir)
    if not legacy_dir.is_dir():
        raise KdInvalidInputError(
            f"--from 必须是存在的旧版 knowledge 目录: {legacy_dir}"
        )
    loaded = []
    for path in sorted(legacy_dir.glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise KdInvalidInputError(
                f"无法读取旧版知识文档 {path.name}: {exc}"
            )
        try:
            parsed = _kd_parse_legacy_doc_text(text, filename_stem=path.stem)
        except KdInvalidInputError as exc:
            raise KdInvalidInputError(f"{path.name}: {exc}")
        loaded.append((path.name, parsed))
    return loaded


# ---- 旧版 pending 日志拒迁谓词（直播槽 + 迁移后的 -legacy 名 + k_entries） ----


def _kd_legacy_json_load(path: Path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return data


def _kd_legacy_path_is_knowledge(value) -> bool:
    if not isinstance(value, str):
        return False
    norm = value.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    return norm.startswith(_KD_LEGACY_KNOWLEDGE_PREFIXES) or norm in (
        "knowledge",
        "k_revs",
    )


def _kd_legacy_import_propagate_is_knowledge(data: dict) -> bool:
    plan = data.get("plan")
    if isinstance(plan, list):
        for item in plan:
            if not isinstance(item, dict):
                continue
            kind = item.get("kind", "knowledge")
            if kind is None or kind == "knowledge":
                return True
    deferred = data.get("deferred")
    if isinstance(deferred, list):
        for item in deferred:
            if isinstance(item, dict) and _kd_legacy_path_is_knowledge(
                item.get("path")
            ):
                return True
    return _kd_legacy_path_is_knowledge(data.get("old_dst_md_path"))


def _kd_legacy_amend_has_k_entries(data: dict) -> bool:
    entries = data.get("k_entries")
    if isinstance(entries, dict):
        entries = list(entries.values())
    if isinstance(entries, list):
        return len(entries) >= 1
    return False


def _kd_legacy_pending_hits(parent_root: Path) -> list:
    """检查旧版父 store 根下是否仍有知识相关 pending 日志（只读）。"""
    parent_root = Path(parent_root)
    hits = []
    if not parent_root.is_dir():
        return hits
    try:
        children = sorted(parent_root.iterdir())
    except OSError:
        return hits
    for path in children:
        name = path.name
        if not path.is_file():
            continue
        if _KD_LEGACY_RELOCATED_RE.match(name):
            hits.append({"name": name, "reason": "relocated-legacy-journal"})
            continue
        if name == _KD_LEGACY_LIVE_TOMBSTONE_NAME:
            data = _kd_legacy_json_load(path)
            if isinstance(data, dict):
                op = data.get("op")
                if op in ("k_delete", "k_merge"):
                    hits.append({"name": name, "reason": f"tombstone-pending:{op}"})
                elif op == "import_propagate" and (
                    _kd_legacy_import_propagate_is_knowledge(data)
                ):
                    hits.append({
                        "name": name,
                        "reason": "import-propagate-knowledge",
                    })
            continue
        if name == _KD_LEGACY_LIVE_AMEND_NAME:
            data = _kd_legacy_json_load(path)
            if isinstance(data, dict) and _kd_legacy_amend_has_k_entries(data):
                hits.append({"name": name, "reason": "amend-pending-k_entries"})
            continue
    return hits


# ---- 规范化与映射 ----


def _kd_normalize_slug_value(raw, fallback_seed) -> str:
    """把任意旧版 slug 规范化为 `^[a-z0-9][a-z0-9-]{0,63}$`（确定性）。"""
    text = str(raw or "").strip().lower()
    text = _KD_NON_SLUG_RE.sub("-", text).strip("-")
    if len(text) > 64:
        text = text[:64].rstrip("-")
    if not text or not KD_SLUG_RE.fullmatch(text):
        digest = hashlib.sha256(str(fallback_seed).encode("utf-8")).hexdigest()[:8]
        text = "doc-" + digest
    return text


def _kd_normalize_legacy_domain(domain) -> str:
    """旧版 domain -> knowledgedock category 语法；违规按确定性规则归一，空/不可救回落 `general`。"""
    raw = str(domain or "").strip()
    if raw and KD_CATEGORY_RE.fullmatch(raw):
        return raw
    text = raw.lower()
    text = _KD_NON_SLUG_RE.sub("-", text).strip("-")
    if len(text) > 32:
        text = text[:32].rstrip("-")
    if text and KD_CATEGORY_RE.fullmatch(text):
        return text
    return "general"


# ---- 正文转换（账本缩进/典型例证 -> 标准 Markdown） ----


def _kd_convert_legacy_body(legacy: dict, slug_by_uid: dict, slug_by_orig: dict) -> str:
    lines = []
    for section in legacy.get("sections") or []:
        title = str(section.get("title", "") or "")
        sec_id = str(section.get("sec_id", "") or "")
        role = str(section.get("role", "") or "")
        if lines:
            lines.append("")
        meta = []
        if sec_id:
            meta.append(f"sec_id={sec_id}")
        if role:
            meta.append(f"role={role}")
        heading = f"## {title}".rstrip()
        if meta:
            heading += " [" + " · ".join(meta) + "]"
        lines.append(heading)
        insight = str(section.get("insight", "") or "").strip("\n")
        if insight:
            lines.append("")
            lines.append(insight)
        body = str(section.get("body", "") or "").strip("\n")
        if body:
            lines.append("")
            lines.append(body)
        for index, example in enumerate(section.get("examples") or [], 1):
            ex_title = str(example.get("title", "") or "")
            lines.append("")
            lines.append(f"### 典型例证 {index}: {ex_title}".rstrip())
            scenario = str(example.get("scenario", "") or "")
            takeaway = str(example.get("takeaway", "") or "")
            if scenario:
                lines.append("")
                lines.append(f"- 场景: {scenario}")
            if takeaway:
                lines.append(f"- 结论: {takeaway}")
    relations = legacy.get("relations") or []
    if relations:
        lines.append("")
        lines.append("> [!补充] 关联知识")
        for rel in relations:
            raw_target = str(rel.get("target_slug", "") or "")
            resolved = _kd_resolve_migration_target(
                rel, slug_by_uid, slug_by_orig
            )
            line = f"> - [[{resolved}]]"
            extras = []
            if rel.get("type"):
                extras.append(f"[{rel['type']}]")
            if rel.get("note"):
                extras.append(str(rel["note"]))
            if raw_target and raw_target != resolved:
                extras.append(f"原 slug: {raw_target}")
            if extras:
                line += " — " + " ".join(extras)
            lines.append(line)
    return "\n".join(lines).strip("\n")


def _kd_resolve_migration_target(
    rel: dict, slug_by_uid: dict, slug_by_orig: dict
) -> str:
    target_uid = str(rel.get("target_uid", "") or "")
    if target_uid and target_uid in slug_by_uid:
        return slug_by_uid[target_uid]
    target_slug = str(rel.get("target_slug", "") or "")
    if target_slug in slug_by_orig:
        return slug_by_orig[target_slug]
    if KD_SLUG_RE.fullmatch(target_slug):
        return target_slug
    return _kd_normalize_slug_value(
        target_slug, fallback_seed=target_uid or target_slug
    )


# ---- 内容单元 + 覆盖核对 oracle ----


def _kd_migration_content_units(
    legacy: dict, slug_by_uid: dict, slug_by_orig: dict
) -> list:
    """该文档必须被输出文本覆盖的内容单元 `(label, text)`（确定性）。"""
    units = []

    def add(label, text):
        if isinstance(text, str) and text.strip():
            units.append((label, text))

    add("title", legacy.get("title"))
    add("summary", legacy.get("summary"))
    add("valid_for", legacy.get("valid_for"))
    for alias in legacy.get("aliases") or []:
        add("alias", alias)
    for extra in legacy.get("frontmatter_extra") or []:
        add("frontmatter_extra_key", extra.get("key"))
        add("frontmatter_extra_line", extra.get("line"))
    for section in legacy.get("sections") or []:
        add("section_sec_id", section.get("sec_id"))
        add("section_role", section.get("role"))
        add("section_title", section.get("title"))
        add("section_insight", section.get("insight"))
        add("section_body", section.get("body"))
        for example in section.get("examples") or []:
            add("example_title", example.get("title"))
            add("example_scenario", example.get("scenario"))
            add("example_takeaway", example.get("takeaway"))
    for rel in legacy.get("relations") or []:
        add("relation_type", rel.get("type"))
        add(
            "relation_target",
            _kd_resolve_migration_target(rel, slug_by_uid, slug_by_orig),
        )
        add("relation_target_original", rel.get("target_slug"))
        add("relation_note", rel.get("note"))
    return units


def _kd_norm_ws(text) -> str:
    return re.sub(r"\s+", " ", str(text)).strip()


def _kd_run_migration_oracle(
    records: list, slug_by_uid: dict, slug_by_orig: dict
) -> dict:
    """100% 覆盖核对：frontmatter 字段等价 + 全部内容单元归一空白子串覆盖。"""
    uncovered = []
    structural = []
    units_checked = 0
    for rec in records:
        legacy = rec["legacy"]
        doc = rec["kd_doc"]
        try:
            parsed = parse_doc_text(rec["text"], slug=rec["slug"])
        except Exception as exc:  # noqa: BLE001 — 归入核对失败报告
            structural.append({
                "slug": rec["slug"],
                "field": "parse",
                "detail": f"{type(exc).__name__}: {exc}",
            })
        else:
            checks = (
                ("k_uid", parsed.k_uid, legacy.get("k_uid", "")),
                ("title", parsed.title, legacy.get("title", "")),
                ("summary", parsed.summary, legacy.get("summary", "")),
                ("tags", parsed.tags, list(legacy.get("aliases") or [])),
                ("valid_for", parsed.valid_for, legacy.get("valid_for", "")),
                ("category", parsed.category, doc.category),
                ("status", parsed.status, doc.status),
                (
                    "raw_blocks",
                    list(parsed.raw_blocks),
                    list(doc.raw_blocks),
                ),
            )
            for field, got, want in checks:
                if got != want:
                    structural.append({
                        "slug": rec["slug"],
                        "field": field,
                        "expected": want,
                        "got": got,
                    })
        haystack = _kd_norm_ws(rec["text"])
        for label, unit in _kd_migration_content_units(
            legacy, slug_by_uid, slug_by_orig
        ):
            units_checked += 1
            needle = _kd_norm_ws(unit)
            if needle and needle not in haystack:
                uncovered.append({
                    "slug": rec["slug"],
                    "unit": label,
                    "text": unit,
                })
    passed = not uncovered and not structural
    return {
        "docs_checked": len(records),
        "units_checked": units_checked,
        "uncovered": uncovered,
        "structural_failures": structural,
        "passed": passed,
    }


# ---- 跳过元数据报告 ----


def _kd_collect_skipped_metadata(parent_root: Path, records: list) -> dict:
    parent_root = Path(parent_root)
    k_revs_dir = parent_root / "k_revs"
    krev_files = (
        sorted(path.name for path in k_revs_dir.glob("*.md"))
        if k_revs_dir.is_dir()
        else []
    )
    absorbed_by_doc = {}
    origin_by_doc = {}
    for rec in records:
        legacy = rec["legacy"]
        absorbed = sorted({
            str(uid)
            for uid in (legacy.get("absorbed_uids") or [])
            if str(uid)
        })
        if absorbed:
            absorbed_by_doc[rec["slug"]] = absorbed
        origins = [
            {
                "topic_id": str(item.get("topic_id", "")),
                "topic_uid": str(item.get("topic_uid", "")),
                "summary": str(item.get("summary", "")),
            }
            for item in (legacy.get("origin_topics") or [])
        ]
        if origins:
            origin_by_doc[rec["slug"]] = origins
    ledger_path = parent_root / "tombstones" / "index.json"
    ledger_present = ledger_path.is_file()
    tombstones_count = 0
    knowledge_count = 0
    if ledger_present:
        data = _kd_legacy_json_load(ledger_path)
        if isinstance(data, dict) and isinstance(data.get("tombstones"), dict):
            tombstones_count = len(data["tombstones"])
            knowledge_count = sum(
                1
                for entry in data["tombstones"].values()
                if isinstance(entry, dict) and entry.get("kind") == "knowledge"
            )
    return {
        "k_revs": {
            "skipped": True,
            "count": len(krev_files),
            "files": krev_files,
        },
        "absorbed_uids": {
            "skipped": True,
            "count": sum(len(v) for v in absorbed_by_doc.values()),
            "by_doc": absorbed_by_doc,
        },
        "origin_topics": {
            "skipped": True,
            "count": sum(len(v) for v in origin_by_doc.values()),
            "by_doc": origin_by_doc,
        },
        "tombstones": {
            "skipped": True,
            "count": tombstones_count,
            "knowledge_count": knowledge_count,
            "ledger_present": ledger_present,
        },
    }


# ---- 书籍推导（顶层 Hub / 显式 --book） ----


def _kd_build_migration_books(
    records: list,
    slug_by_uid: dict,
    slug_by_orig: dict,
    books_from_extends: bool,
    book_specs,
) -> list:
    by_slug = {rec["slug"]: rec for rec in records}
    books = []
    if books_from_extends:
        outgoing = {rec["slug"]: set() for rec in records}
        incoming = {rec["slug"]: set() for rec in records}
        for rec in records:
            for rel in rec["legacy"].get("relations") or []:
                if rel.get("type") != "extends":
                    continue
                target = _kd_resolve_migration_target(
                    rel, slug_by_uid, slug_by_orig
                )
                if target == rec["slug"] or target not in outgoing:
                    continue
                outgoing[rec["slug"]].add(target)
                incoming[target].add(rec["slug"])
        hubs = sorted(
            slug
            for slug in outgoing
            if not outgoing[slug] and incoming[slug]
        )
        hub_set = set(hubs)
        if not hubs:
            return []
        assigned = {hub: [] for hub in hubs}
        for rec in records:
            slug = rec["slug"]
            if slug in hub_set:
                continue
            if not outgoing[slug]:
                continue
            seen = set()
            stack = list(outgoing[slug])
            reachable = set()
            while stack:
                current = stack.pop()
                if current in seen:
                    continue
                seen.add(current)
                if current in hub_set:
                    reachable.add(current)
                stack.extend(outgoing.get(current, ()))
            if not reachable:
                continue
            chosen = min(reachable)
            assigned[chosen].append(slug)
        for hub in hubs:
            hub_rec = by_slug[hub]
            companions = sorted(
                assigned[hub],
                key=lambda slug: (
                    by_slug[slug]["kd_doc"].updated_at,
                    slug,
                ),
            )
            chapters = [hub, *companions]
            hub_doc = hub_rec["kd_doc"]
            book = KdBook(
                book_id=hub,
                title=hub_doc.title,
                category=hub_doc.category,
                summary=hub_doc.summary,
                updated_at=hub_doc.updated_at,
                intro="",
                parts=[(
                    None,
                    [
                        KdBookEntry(
                            target_slug=slug,
                            heading="",
                            display="",
                            gloss="",
                        )
                        for slug in chapters
                    ],
                )],
                raw_blocks=[],
            )
            books.append({
                "book_id": hub,
                "title": book.title,
                "category": book.category,
                "chapters": chapters,
                "text": render_book_text(book),
                "relpath": f"books/{hub}.md",
            })
        return books
    seen_books = set()
    for spec in book_specs or []:
        if not isinstance(spec, str) or spec.count(":") < 2:
            raise KdInvalidInputError(
                f"--book 规格需 <id:title:slugs>: {spec!r}"
            )
        book_id, title, slugs_text = spec.split(":", 2)
        book_id = book_id.strip()
        title = title.strip()
        validate_slug(book_id)
        if not title:
            raise KdInvalidInputError(f"--book {book_id} 标题不得为空")
        slugs = [item.strip() for item in slugs_text.split(",") if item.strip()]
        if not slugs:
            raise KdInvalidInputError(f"--book {book_id} 至少需要一个 slug")
        resolved = []
        for item in slugs:
            slug = item if item in by_slug else slug_by_orig.get(item)
            if slug is None or slug not in by_slug:
                raise KdInvalidInputError(
                    f"--book {book_id} 引用未知文档: {item}"
                )
            if slug not in resolved:
                resolved.append(slug)
        if book_id in seen_books:
            raise KdInvalidInputError(f"--book 重复 book_id: {book_id}")
        seen_books.add(book_id)
        first_doc = by_slug[resolved[0]]["kd_doc"]
        updated = max(
            (by_slug[slug]["kd_doc"].updated_at for slug in resolved),
            default=first_doc.updated_at,
        )
        book = KdBook(
            book_id=book_id,
            title=title,
            category=first_doc.category,
            summary="",
            updated_at=updated or _kd_today(),
            intro="",
            parts=[(
                None,
                [
                    KdBookEntry(
                        target_slug=slug, heading="", display="", gloss=""
                    )
                    for slug in resolved
                ],
            )],
            raw_blocks=[],
        )
        books.append({
            "book_id": book_id,
            "title": title,
            "category": first_doc.category,
            "chapters": resolved,
            "text": render_book_text(book),
            "relpath": f"books/{book_id}.md",
        })
    return books


# ---- 迁移计划（纯只读；覆盖核对失败在写任何 kd-store 文件前拒绝） ----


def _kd_parse_mark_raw(mark_raw_arg) -> set:
    marked = set()
    if not mark_raw_arg:
        return marked
    values = mark_raw_arg if isinstance(mark_raw_arg, (list, tuple)) else [mark_raw_arg]
    for value in values:
        for item in str(value).split(","):
            item = item.strip()
            if item:
                marked.add(item)
    return marked


def _kd_build_migration_plan(
    legacy_dir: Path,
    mark_raw_arg,
    books_from_extends: bool,
    book_specs,
) -> dict:
    legacy_docs = _kd_migrate_load_legacy_docs(legacy_dir)
    parent_root = Path(legacy_dir).resolve().parent
    mark_raw = _kd_parse_mark_raw(mark_raw_arg)
    valid_original_slugs = {
        str(legacy.get("k_slug") or "")
        for _name, legacy in legacy_docs
        if KD_SLUG_RE.fullmatch(str(legacy.get("k_slug") or ""))
    }
    used = set()
    slug_by_orig = {}
    slug_by_uid = {}
    slug_normalizations = []
    records = []
    domain_mapping = []
    marked_raw = []
    frontmatter_conflicts = []
    for file_name, legacy in legacy_docs:
        orig = str(legacy.get("k_slug") or "").strip() or Path(file_name).stem
        if KD_SLUG_RE.fullmatch(orig) and orig not in used:
            slug = orig
            legacy_slugs = []
        else:
            base = _kd_normalize_slug_value(
                orig, fallback_seed=legacy.get("k_uid") or file_name
            )
            reserved = valid_original_slugs - used
            candidate = base
            suffix = 2
            while candidate in used or candidate in reserved:
                tail = f"-{suffix}"
                candidate = base[: 64 - len(tail)].rstrip("-") + tail
                suffix += 1
            slug = candidate
            collision = bool(
                KD_SLUG_RE.fullmatch(orig) and orig in used
            )
            # F1：绝不把另一个迁移文档的 live slug 写进 legacy_slugs
            # （否则 _kd_book_neighbors 会把该 slug 的书籍误判为本文档邻居）。
            legacy_slugs = []
            slug_normalizations.append({
                "original": orig,
                "normalized": slug,
                "k_uid": legacy.get("k_uid", ""),
                "legacy_slug_persisted": False,
                "reason": (
                    "collision" if collision else "invalid_slug_grammar"
                ),
            })
        used.add(slug)
        slug_by_orig[orig] = slug
        if legacy.get("k_uid"):
            slug_by_uid.setdefault(legacy["k_uid"], slug)
        raw_blocks = []
        for extra in legacy.get("frontmatter_extra") or []:
            extra_key = str(extra.get("key", ""))
            extra_line = str(extra.get("line", ""))
            if extra_key in _KD_KD_FRONTMATTER_KEYS:
                frontmatter_conflicts.append({
                    "slug": slug,
                    "key": extra_key,
                    "line": extra_line,
                    "reason": "kd-core-key-collision",
                })
            elif _KEY_LINE_RE.match(extra_line) is None:
                frontmatter_conflicts.append({
                    "slug": slug,
                    "key": extra_key,
                    "line": extra_line,
                    "reason": "unrepresentable-frontmatter-line",
                })
            else:
                raw_blocks.append(extra_line)
        records.append({
            "file_name": file_name,
            "orig_slug": orig,
            "slug": slug,
            "legacy_slugs": legacy_slugs,
            "raw_blocks": raw_blocks,
            "legacy": legacy,
        })
    if frontmatter_conflicts:
        detail = json.dumps(
            {"frontmatter_conflicts": frontmatter_conflicts},
            ensure_ascii=False,
            sort_keys=True,
        )
        raise KdInvalidInputError(
            f"旧版未知 frontmatter 无法无损保留（0 写入）: {detail}"
        )

    for rec in records:
        legacy = rec["legacy"]
        slug = rec["slug"]
        raw_domain = str(legacy.get("domain", "") or "").strip()
        category = _kd_normalize_legacy_domain(raw_domain)
        if category != raw_domain:
            domain_mapping.append({
                "slug": slug,
                "from": raw_domain,
                "to": category,
                "fallback": category == "general",
            })
        status = (
            KD_STATUS_RAW
            if (slug in mark_raw or rec["orig_slug"] in mark_raw)
            else KD_STATUS_CURATED
        )
        if status == KD_STATUS_RAW:
            marked_raw.append(slug)
        body = _kd_convert_legacy_body(
            legacy, slug_by_uid, slug_by_orig
        )
        doc = KdDoc(
            slug=slug,
            k_uid=str(legacy.get("k_uid") or ""),
            title=str(legacy.get("title") or ""),
            category=category,
            tags=list(legacy.get("aliases") or []),
            summary=str(legacy.get("summary") or ""),
            valid_for=str(legacy.get("valid_for") or ""),
            status=status,
            updated_at=str(legacy.get("updated_at") or "") or _kd_today(),
            legacy_slugs=list(rec["legacy_slugs"]),
            body=body,
            raw_blocks=list(rec["raw_blocks"]),
        )
        rec["kd_doc"] = doc
        rec["text"] = render_doc_text(doc)
        rec["relpath"] = f"docs/{slug}.md"

    books = _kd_build_migration_books(
        records,
        slug_by_uid,
        slug_by_orig,
        books_from_extends,
        book_specs,
    )
    for book in books:
        # 书籍必须可按 knowledgedock 编解码器解析（fail closed）
        try:
            parse_book_text(book["text"], book_id=book["book_id"])
        except (KdYamlError, KdInvalidInputError) as exc:
            raise KdInvalidInputError(
                f"生成的书籍 {book['book_id']} 不可解析: {exc}"
            )
    oracle = _kd_run_migration_oracle(records, slug_by_uid, slug_by_orig)
    if not oracle["passed"]:
        detail = json.dumps(
            {
                "uncovered": oracle["uncovered"],
                "structural_failures": oracle["structural_failures"],
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        raise KdInvalidInputError(
            f"迁移覆盖核对失败（0 写入）: {detail}"
        )
    return {
        "records": records,
        "books": books,
        "oracle": oracle,
        "slug_by_uid": slug_by_uid,
        "slug_by_orig": slug_by_orig,
        "slug_normalizations": slug_normalizations,
        "domain_mapping": domain_mapping,
        "marked_raw": sorted(set(marked_raw)),
        "legacy_slugs": {
            rec["slug"]: list(rec["legacy_slugs"])
            for rec in records
            if rec["legacy_slugs"]
        },
        "skipped_metadata": _kd_collect_skipped_metadata(
            parent_root, records
        ),
    }


def cmd_migrate_topicdock(args):
    """`knowledgedock migrate-topicdock --from <legacy_knowledge_dir> [--mark-raw <slugs>]
    [--books-from-extends | --book <id:title:slugs>] [--ignore-pending]`。"""
    store = _kd_resolve_cli_store(args)
    from_dir = getattr(args, "from_dir", None)
    if not from_dir:
        raise KdUsageError("migrate-topicdock 需要 --from <legacy_knowledge_dir>")
    legacy_dir = Path(from_dir).expanduser().resolve()
    if not legacy_dir.is_dir():
        raise KdInvalidInputError(
            f"--from 必须是存在的旧版 knowledge 目录: {from_dir}"
        )
    books_from_extends = bool(getattr(args, "books_from_extends", False))
    book_specs = list(getattr(args, "book", None) or [])
    if books_from_extends and book_specs:
        raise KdUsageError("--books-from-extends 与 --book 互斥")
    ignore_pending = bool(getattr(args, "ignore_pending", False))
    parent_root = legacy_dir.parent
    hits = _kd_legacy_pending_hits(parent_root)
    if hits and not ignore_pending:
        names = ", ".join(f"{item['name']}({item['reason']})" for item in hits)
        raise KdInvalidInputError(
            f"旧版父 store 仍存在知识相关 pending 日志: {names}；"
            "先在旧 store 收敛/归档，或显式传 --ignore-pending"
        )
    plan = _kd_build_migration_plan(
        legacy_dir,
        getattr(args, "mark_raw", None),
        books_from_extends,
        book_specs,
    )
    changes = [
        KdFileChange(
            relpath=rec["relpath"],
            kind=KD_FILE_KIND_CREATE,
            post_text=rec["text"],
        )
        for rec in plan["records"]
    ]
    changes.extend(
        KdFileChange(
            relpath=book["relpath"],
            kind=KD_FILE_KIND_CREATE,
            post_text=book["text"],
        )
        for book in plan["books"]
    )
    result = None
    if changes:
        result = _kd_apply_with_guards(
            store,
            KD_MIGRATE_OP,
            changes,
            flags=_kd_mutation_flags(args),
        )
    payload = {
        "schema_version": KD_SCHEMA_VERSION,
        "status": "OK",
        "store_root": str(store.root),
        "source": str(legacy_dir),
        "docs_created": len(plan["records"]),
        "books_created": len(plan["books"]),
        "documents": [
            {
                "slug": rec["slug"],
                "k_uid": rec["kd_doc"].k_uid,
                "relpath": rec["relpath"],
                "status": rec["kd_doc"].status,
                "category": rec["kd_doc"].category,
                "legacy_slugs": list(rec["legacy_slugs"]),
            }
            for rec in plan["records"]
        ],
        "books": [
            {
                "book_id": book["book_id"],
                "title": book["title"],
                "category": book["category"],
                "chapters": list(book["chapters"]),
            }
            for book in plan["books"]
        ],
        "oracle": plan["oracle"],
        "skipped_metadata": plan["skipped_metadata"],
        "domain_mapping": plan["domain_mapping"],
        "slug_normalizations": plan["slug_normalizations"],
        "legacy_slugs": plan["legacy_slugs"],
        "marked_raw": plan["marked_raw"],
        "pending_ignored": hits,
        "source_writes": 0,
        "undo_entry_id": result["undo_entry_id"] if result else None,
        "undo_state": result["undo_state"] if result else None,
    }
    sync_warning = _kd_post_commit_sync(store)
    if sync_warning:
        payload["derived_sync_warning"] = sync_warning
    return payload, KD_EXIT_OK


# ---- R1–R4 再平衡规划辅助（只产出建议，不注册命令、不写盘） ----


def _kd_split_standard_sections(body: str):
    """按 `## ` ATX 标题（围栏外）切分标准 Markdown：返回 `(intro, sections)`。"""
    intro_lines = []
    sections = []
    current = None
    for line, kind, _mermaid in _kd_iter_body_lines(body):
        if kind == "prose":
            match = _KD_STD_SECTION_HEADING_RE.match(line)
            if match is not None:
                current = {"heading": match.group(1).strip(), "lines": []}
                sections.append(current)
                continue
        if current is None:
            intro_lines.append(line)
        else:
            current["lines"].append(line)
    result = [
        {
            "heading": sec["heading"],
            "body": "\n".join(sec["lines"]).strip("\n"),
        }
        for sec in sections
    ]
    return "\n".join(intro_lines).strip("\n"), result


def kd_plan_r1_section_fusion(
    doc: KdDoc, *, max_section_chars: int = KD_REBALANCE_SECTION_FUSE_CHARS
) -> list:
    """R1 小节融合建议：相邻且各自内容均 <= 阈值的小节建议合并。"""
    _intro, sections = _kd_split_standard_sections(doc.body)
    sizes = [
        len(sec["heading"]) + len(sec["body"]) for sec in sections
    ]
    suggestions = []
    for idx in range(len(sections) - 1):
        if sizes[idx] <= max_section_chars and sizes[idx + 1] <= max_section_chars:
            suggestions.append({
                "kind": "section_fusion",
                "slug": doc.slug,
                "headings": [
                    sections[idx]["heading"],
                    sections[idx + 1]["heading"],
                ],
                "combined_chars": sizes[idx] + sizes[idx + 1],
                "reason": (
                    f"相邻小节均不超过 {max_section_chars} 字符，"
                    "可合并为更完整的一节（经 knowledgedock write --base-sha 执行）"
                ),
                "command": {
                    "command": "write",
                    "slug": doc.slug,
                    "requires": ["--base-sha", "--from-file"],
                },
            })
    return suggestions


def kd_plan_r2_doc_reorder(store: KdStore) -> list:
    """R2 文档次序建议：若书内后置章节被前置章节正文引用，建议将其前移。"""
    docs, _invalid = scan_docs(store)
    doc_by_slug = {doc.slug: doc for doc in docs}
    books, _invalid_books = scan_books(store)
    suggestions = []
    for book in books:
        for part_title, entries in book.parts:
            order = [entry.target_slug for entry in entries]
            if len(order) < 2:
                continue
            position = {slug: idx for idx, slug in enumerate(order)}
            moved = []
            for entry in entries:
                doc = doc_by_slug.get(entry.target_slug)
                if doc is None:
                    continue
                for target in _kd_extract_wikilinks(doc.body):
                    if target == entry.target_slug or target not in position:
                        continue
                    if position[target] > position[entry.target_slug]:
                        item = {
                            "slug": target,
                            "before": entry.target_slug,
                        }
                        if item not in moved:
                            moved.append(item)
            if not moved:
                continue
            new_order = list(order)
            for item in moved:
                if item["slug"] in new_order:
                    new_order.remove(item["slug"])
                    anchor = (
                        new_order.index(item["before"])
                        if item["before"] in new_order
                        else len(new_order)
                    )
                    new_order.insert(anchor, item["slug"])
            if new_order == order:
                continue
            suggestions.append({
                "kind": "doc_reorder",
                "book_id": book.book_id,
                "part_title": part_title,
                "current_order": order,
                "suggested_order": new_order,
                "moved": moved,
                "reason": "被引用文档当前排在其引用者之后",
                "command": {
                    "command": "book",
                    "action": "reorder",
                    "book_id": book.book_id,
                },
            })
    return suggestions


def kd_plan_r3_doc_split(
    store: KdStore,
    slug: str,
    child_slug: str,
    section_headings,
    *,
    child_title=None,
    child_k_uid=None,
) -> dict:
    """R3 文档拆分建议：父文档收敛为直觉 + `[[child]]`，子文档承接指定小节，
    并给出 owning `books/*.md` 的插入建议（不写盘）。"""
    validate_slug(slug)
    child_slug = validate_slug(child_slug)
    if slug == child_slug:
        raise KdInvalidInputError("R3 split 的父/子 slug 不能相同")
    doc_path = store.docs_dir / f"{slug}.md"
    if not doc_path.is_file():
        raise KdNotFoundError(f"文档不存在: {slug}")
    if (store.docs_dir / f"{child_slug}.md").exists():
        raise KdInvalidInputError(f"子文档目标已存在: {child_slug}")
    raw = doc_path.read_bytes()
    base_sha = hashlib.sha256(raw).hexdigest()
    parent = parse_doc_text(raw.decode("utf-8"), slug=slug)
    intro, sections = _kd_split_standard_sections(parent.body)
    if not isinstance(section_headings, (list, tuple)) or not section_headings:
        raise KdInvalidInputError("R3 split 需要非空的待迁移小节标题列表")
    remaining = list(sections)
    moved_sections = []
    for heading_name in [str(item) for item in section_headings]:
        found = None
        for idx, sec in enumerate(remaining):
            if sec["heading"] == heading_name:
                found = remaining.pop(idx)
                break
        if found is None:
            raise KdInvalidInputError(
                f"文档 {slug} 未找到待拆分小节: {heading_name}"
            )
        moved_sections.append(found)
    kept_sections = remaining
    resolved_child_title = child_title or f"{parent.title} — 细节"
    child_parts = []
    for sec in moved_sections:
        if child_parts:
            child_parts.append("")
        child_parts.append(f"## {sec['heading']}")
        if sec["body"]:
            child_parts.append("")
            child_parts.append(sec["body"])
    child_body = "\n".join(child_parts).strip("\n")
    parent_parts = []
    if intro:
        parent_parts.append(intro)
        parent_parts.append("")
    for sec in kept_sections:
        parent_parts.append(f"## {sec['heading']}")
        if sec["body"]:
            parent_parts.append("")
            parent_parts.append(sec["body"])
        parent_parts.append("")
    parent_parts.append(
        f"深入细节见子文档 [[{child_slug}]]（{resolved_child_title}）。"
    )
    parent_body = "\n".join(parent_parts).strip("\n")
    new_parent = KdDoc(
        slug=slug,
        k_uid=parent.k_uid,
        title=parent.title,
        category=parent.category,
        tags=list(parent.tags),
        summary=parent.summary,
        valid_for=parent.valid_for,
        status=parent.status,
        updated_at=parent.updated_at,
        legacy_slugs=list(parent.legacy_slugs),
        body=parent_body,
        raw_blocks=list(parent.raw_blocks),
    )
    new_child = KdDoc(
        slug=child_slug,
        k_uid=child_k_uid or _kd_new_k_uid(),
        title=resolved_child_title,
        category=parent.category,
        tags=list(parent.tags),
        summary=parent.summary,
        valid_for=parent.valid_for,
        status=parent.status,
        updated_at=_kd_today(),
        legacy_slugs=[],
        body=child_body,
        raw_blocks=[],
    )
    books, _invalid_books = scan_books(store)
    book_insertions = []
    for book in books:
        for part_title, entries in book.parts:
            slugs = [entry.target_slug for entry in entries]
            if slug not in slugs:
                continue
            position = slugs.index(slug)
            suggested = list(slugs)
            suggested.insert(position + 1, child_slug)
            book_insertions.append({
                "book_id": book.book_id,
                "relpath": f"books/{book.book_id}.md",
                "part_title": part_title,
                "after_slug": slug,
                "target_slug": child_slug,
                "suggested_slugs": suggested,
                "command": {
                    "command": "book",
                    "action": "add",
                    "book_id": book.book_id,
                    "target_slug": child_slug,
                    "after": slug,
                },
            })
    commands = [
        {
            "command": "write",
            "slug": slug,
            "requires": ["--base-sha", "--from-file"],
            "args": ["--base-sha", base_sha, "--from-file", "<parent-draft>"],
        },
        {
            "command": "write",
            "slug": child_slug,
            "requires": ["--create", "--from-file"],
            "args": ["--create", "--from-file", "<child-draft>"],
        },
    ]
    for insertion in book_insertions:
        commands.append({
            "command": "book",
            "action": "add",
            "book_id": insertion["book_id"],
            "target_slug": child_slug,
            "after": slug,
        })
    return {
        "kind": "doc_split",
        "parent_slug": slug,
        "child_slug": child_slug,
        "moved_sections": [sec["heading"] for sec in moved_sections],
        "remaining_sections": [sec["heading"] for sec in kept_sections],
        "parent": {
            "slug": slug,
            "base_sha": base_sha,
            "body": parent_body,
            "draft_text": render_doc_text(new_parent),
        },
        "child": {
            "slug": child_slug,
            "title": resolved_child_title,
            "category": new_child.category,
            "tags": list(new_child.tags),
            "summary": new_child.summary,
            "body": child_body,
            "draft_text": render_doc_text(new_child),
        },
        "book_insertions": book_insertions,
        "commands": commands,
    }


def kd_plan_r4_shelf_rebalance(store: KdStore) -> dict:
    """R4 书架再平衡谓词：同 category >=3 篇 → book 建议；词元重叠 → merge 建议。"""
    docs, _invalid = scan_docs(store)
    doc_by_slug = {doc.slug: doc for doc in docs}
    categories = {}
    for doc in docs:
        categories.setdefault(doc.category, []).append(doc)
    book_suggestions = []
    for category in sorted(categories):
        group = categories[category]
        if len(group) < KD_REBALANCE_CLUSTER_MIN:
            continue
        ordered = sorted(doc.slug for doc in group)
        candidate_id = f"{category}-book"
        if not KD_SLUG_RE.fullmatch(candidate_id):
            candidate_id = "shelf-book"
        book_suggestions.append({
            "kind": "book_suggestion",
            "category": category,
            "slugs": ordered,
            "suggested_book_id": candidate_id,
            "reason": (
                f"同 category `{category}` 下有 {len(group)} 篇文档"
                f"（阈值 {KD_REBALANCE_CLUSTER_MIN}），建议聚合成书"
            ),
            "command": {
                "command": "book",
                "action": "create",
                "suggested_book_id": candidate_id,
            },
        })
    doc_tokens = {}
    for doc in docs:
        text = " ".join(
            [doc.title, " ".join(str(tag) for tag in doc.tags), doc.summary]
        )
        doc_tokens[doc.slug] = set(tokenize(text))
    merge_suggestions = []
    slugs = sorted(doc_tokens)
    for i in range(len(slugs)):
        for j in range(i + 1, len(slugs)):
            slug_a, slug_b = slugs[i], slugs[j]
            tokens_a, tokens_b = doc_tokens[slug_a], doc_tokens[slug_b]
            if not tokens_a or not tokens_b:
                continue
            union = tokens_a | tokens_b
            shared = tokens_a & tokens_b
            score = len(shared) / len(union)
            if score < KD_REBALANCE_OVERLAP_THRESHOLD:
                continue
            doc_a, doc_b = doc_by_slug[slug_a], doc_by_slug[slug_b]
            if len(doc_b.body) > len(doc_a.body) or (
                len(doc_b.body) == len(doc_a.body) and slug_b < slug_a
            ):
                src, dst = slug_a, slug_b
            else:
                src, dst = slug_b, slug_a
            merge_suggestions.append({
                "kind": "merge_suggestion",
                "src_slug": src,
                "dst_slug": dst,
                "overlap": round(score, 4),
                "shared_terms": sorted(shared),
                "reason": (
                    f"两篇文档词元重叠 {score:.2f} >= "
                    f"{KD_REBALANCE_OVERLAP_THRESHOLD}，建议 knowledgedock merge"
                ),
                "command": {
                    "command": "merge",
                    "src_slug": src,
                    "dst_slug": dst,
                },
            })
    return {
        "book_suggestions": book_suggestions,
        "merge_suggestions": merge_suggestions,
        "suggestions": [*book_suggestions, *merge_suggestions],
    }


# ---- `doctor --fix-rebind`：按 target_k_uid 唯一匹配重绑孤儿 capture ----


def kd_plan_fix_rebind(store: KdStore):
    """构造孤儿 capture 重绑计划 `(changes, summary, extra_targets)`（锁内重算用）。"""
    docs, _invalid = scan_docs(store)
    doc_slugs = {doc.slug for doc in docs}
    uid_map = {}
    for doc in docs:
        uid_map.setdefault(doc.k_uid, []).append(doc.slug)
    changes = []
    relocations = []
    ambiguous = []
    unmatched = []
    planned_targets = set()
    for dir_slug, capture_id, relpath, parsed in _kd_scan_capture_entries(store):
        if parsed is None:
            continue
        if parsed.target_slug in doc_slugs:
            continue
        base_info = {
            "relpath": relpath,
            "dir_slug": dir_slug,
            "capture_id": capture_id,
            "target_slug": parsed.target_slug,
            "target_k_uid": parsed.target_k_uid,
        }
        candidates = sorted(uid_map.get(parsed.target_k_uid, []))
        if len(candidates) > 1:
            ambiguous.append(dict(
                base_info,
                candidates=candidates,
                reason="多个文档共享同一 target_k_uid",
            ))
            continue
        if not candidates:
            unmatched.append(dict(
                base_info,
                reason="target_k_uid 无匹配文档",
            ))
            continue
        new_slug = candidates[0]
        new_relpath = f"captures/{new_slug}/{capture_id}.md"
        if new_relpath in planned_targets:
            raise KdInvalidInputError(
                f"重绑目标冲突（多个孤儿 capture 指向同一路径）: {new_relpath}"
            )
        planned_targets.add(new_relpath)
        if new_relpath != relpath and (store.root / new_relpath).exists():
            raise KdInvalidInputError(f"目标 capture 已存在，拒绝覆盖: {new_relpath}")
        old_path = store.root / relpath
        raw = old_path.read_bytes()
        old_sha = hashlib.sha256(raw).hexdigest()
        new_text = None
        try:
            old_text = raw.decode("utf-8")
        except UnicodeDecodeError:
            old_text = None
        if old_text is not None:
            rewritten, _hits = _kd_rewrite_capture_text(
                old_text,
                capture_id,
                dir_slug,
                new_slug,
                new_target_slug=new_slug,
            )
            new_text = rewritten
        if new_text is None:
            parsed.target_slug = new_slug
            new_text = render_capture_text(parsed)
        if new_relpath == relpath:
            changes.append(
                KdFileChange(
                    relpath=relpath,
                    kind=KD_FILE_KIND_REPLACE,
                    expected_sha=old_sha,
                    post_text=new_text,
                )
            )
        else:
            changes.append(
                KdFileChange(
                    relpath=new_relpath,
                    kind=KD_FILE_KIND_CREATE,
                    post_text=new_text,
                )
            )
            changes.append(
                KdFileChange(
                    relpath=relpath,
                    kind=KD_FILE_KIND_DELETE,
                    expected_sha=old_sha,
                )
            )
        relocations.append(dict(
            base_info,
            new_slug=new_slug,
            from_relpath=relpath,
            to_relpath=new_relpath,
        ))
    summary = {
        "relocations": relocations,
        "moved_captures": [item["to_relpath"] for item in relocations],
        "ambiguous_captures": ambiguous,
        "unmatched_captures": unmatched,
    }
    return changes, summary, {}


def _kd_cmd_doctor_fix_rebind(store: KdStore, args):
    """`knowledgedock doctor --fix-rebind [--dry-run] [--yes --plan-token <tok>]
    [--no-undo] [--ignore-interrupted]`（守卫优先多文件变更）。"""
    dry_run = bool(getattr(args, "dry_run", False))
    plan_token_text = getattr(args, "plan_token", None)
    yes = bool(getattr(args, "yes", False))
    flags = _kd_mutation_flags(args)
    if dry_run:
        changes, summary, extra_targets = kd_plan_fix_rebind(store)
        token = _kd_plan_token_from_plan(changes, extra_targets) if changes else {}
        payload = {
            "schema_version": KD_SCHEMA_VERSION,
            "status": "OK",
            "store_root": str(store.root),
            "action": "fix-rebind",
            "dry_run": True,
            "plan_token": _kd_encode_plan_token(token) if token else None,
            "targets": sorted(token),
        }
        payload.update(summary)
        return payload, KD_EXIT_OK
    if not plan_token_text or not yes:
        raise KdUsageError(
            "doctor --fix-rebind 应用需要 --yes --plan-token <tok>"
            "（先 --dry-run 获取 plan_token）"
        )
    token = _kd_decode_plan_token(plan_token_text)
    state = {}
    result = _kd_apply_with_guards(
        store,
        KD_FIX_REBIND_OP,
        None,
        plan_token=token,
        flags=flags,
        prepare=_kd_make_plan_prepare(kd_plan_fix_rebind, state),
    )
    summary = state["summary"]
    for item in summary["relocations"]:
        _kd_prune_empty_dirs(store.captures_dir / item["dir_slug"])
    payload = {
        "schema_version": KD_SCHEMA_VERSION,
        "status": "OK",
        "store_root": str(store.root),
        "action": "fix-rebind",
        "dry_run": False,
        "undo_entry_id": result["undo_entry_id"],
        "undo_state": result["undo_state"],
    }
    payload.update(summary)
    sync_warning = _kd_post_commit_sync(store)
    if sync_warning:
        payload["derived_sync_warning"] = sync_warning
    return payload, KD_EXIT_OK
