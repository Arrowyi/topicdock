# ===================== ed L4.6: migrate-janus 只读稳态快照迁移器（C6/F5/AC8） =====================
# 严格只读源库：拷贝源库 + 同目录 `-wal`/`-shm` 到 0700 临时目录 → 源三文件
# `(mtime_ns, size)` 前后稳态复核（最多 3 次尝试）→ 副本三文件 SHA-256 快照指纹 →
# 副本 `PRAGMA integrity_check` → 仅读 `status='active'` 的 `user_preferences` /
# `experience_items` 两表（精确列名，不读其它表）→ C6 确定性 fail-closed 分类
# （敏感优先 → AGENTS.md 重复 → 一次性/topicdock 重复 → 规范实体/避坑映射 →
# 未归类 skip:unclassified_review）→ `plan_token`（绑定快照指纹与计划内容）→
# `--apply --plan-token` 经既有守卫写框架原子落盘并刷新索引与绑定 2B 地图。
# 任何退出路径（含异常）`try/finally` 必删临时目录；源目录零写入。

import shutil
import tempfile

ED_MIGRATE_SCHEMA_VERSION = 1
ED_MIGRATE_TMP_PREFIX = "experiencedock-migrate-"
ED_MIGRATE_MAX_ATTEMPTS = 3
ED_MIGRATE_IDENTITY_REASON = "migrate-janus merge"
ED_MIGRATE_SENSITIVE_TARGET_DOC = "migrated-sensitive"

# 可观测/测试注入 seam：记录迁移步骤事件（默认 no-op；可抛错验证 finally 清理）。
ED_MIGRATE_TRACE_HOOK = None

ED_MIGRATE_SENSITIVE_RE = re.compile(
    r"健康|体检|病|药|医|性功能|收入|负债|存款|工资|奖金|离婚|银行|证件|密码|token|secret|api.?key",
    re.IGNORECASE,
)
ED_MIGRATE_ONESHOT_KEY_RE = re.compile(r"^shopping\.[^.]+\.(budget|criteria)")
ED_MIGRATE_ONESHOT_KEYS = frozenset(("耳机预算", "选购权重", "降噪耳机形态"))
ED_MIGRATE_AGENTS_PREFIXES = ("engineering.", "impact-verification")
ED_MIGRATE_WEIGHT_KEYS = frozenset(
    ("body_profile", "body-basics-profile", "profile.weight")
)
ED_MIGRATE_SELF_KEYS = frozenset(
    ("schedule-constraint", "是否戴眼镜", "手机系统", "外观/瘦脸改善方式")
)
ED_MIGRATE_KEY_TRANSLATIONS = {
    "body_profile": "body.weight",
    "body-basics-profile": "body.weight",
    "profile.weight": "body.weight",
    "是否戴眼镜": "wear-glasses",
    "手机系统": "phone-os",
    "外观/瘦脸改善方式": "appearance-improvement",
}
ED_MIGRATE_VERDICT_SIGNALS = ("verdict", "use-case", "勿重新推", "排除", "避坑")
ED_MIGRATE_ENTITY_TITLES = {
    "self": "本人",
    "family": "家人",
    "env-local": "本机环境",
    ED_MIGRATE_SENSITIVE_TARGET_DOC: "敏感个人档案（私有）",
}
ED_MIGRATE_ENTITY_ORDER = (
    "self",
    "family",
    "env-local",
    ED_MIGRATE_SENSITIVE_TARGET_DOC,
)
ED_MIGRATE_AGENTS_DEFAULT_PARTS = (".config", "opencode", "AGENTS.md")
ED_MIGRATE_TOPICDOCK_DEFAULT_DIRNAME = ".topicdock"
# 迁移产生的 verdict 课程一律落 life 域：工程类 lessons 严禁静默自动写。
ED_MIGRATE_LESSON_DOMAIN = "life"

_ED_MIGRATE_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$")


class EdMigrateError(EdError):
    """迁移快照/源库读取失败（结构化错误 → exit 1）。"""


def ed_migrate_trace(event: str, info=None) -> None:
    hook = ED_MIGRATE_TRACE_HOOK
    if hook is not None:
        hook(event, info)


# ---- 文本 / 日期 / 标识符小助手 ----


def _ed_migrate_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        text = value.decode("utf-8", errors="replace")
    elif isinstance(value, str):
        text = value
    else:
        text = str(value)
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _ed_migrate_oneline(value) -> str:
    return re.sub(r"\s+", " ", _ed_migrate_text(value)).strip()


def _ed_migrate_date(value, fallback=None) -> str:
    text = _ed_migrate_text(value).strip()
    if len(text) >= 10 and _ED_DATE_RE.fullmatch(text[:10]):
        try:
            return ed_validate_date(text[:10], "updated_at")
        except EdInvalidInputError:
            pass
    if re.fullmatch(r"\d{10,16}", text):
        number = int(text)
        seconds = number / 1000.0 if number >= 10**11 else float(number)
        try:
            return time.strftime("%Y-%m-%d", time.gmtime(seconds))
        except (OverflowError, OSError, ValueError):
            pass
    if fallback is not None:
        return fallback
    return ed_today()


def _ed_migrate_row_sort_id(source_id):
    try:
        return (0, int(source_id))
    except (TypeError, ValueError):
        return (1, str(source_id))


def _ed_migrate_entry_key(source_key: str) -> str:
    """源键 → 合法 ed 条目 key（显式翻译表 → KEY_RE 原样 → 确定性哈希键）。"""
    key = source_key or ""
    known = ED_MIGRATE_KEY_TRANSLATIONS.get(key)
    if known is not None:
        return known
    if KEY_RE.fullmatch(key):
        return key
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
    return f"m-{digest}"


def _ed_migrate_lesson_id(rec) -> str:
    raw = f"{rec['source']}:{rec['source_id']}:{rec['key']}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    slug = re.sub(r"[^a-z0-9]+", "-", rec["key"].lower()).strip("-")[:48].strip("-")
    if slug and slug[0].isalnum():
        candidate = f"{slug}-{digest}"
    else:
        candidate = f"migrated-lesson-{digest}"
    return validate_doc_id(candidate[:64])


# ---- 稳态快照（源库只读、临时副本 0700、try/finally 必删） ----


def _ed_migrate_source_parts(source: Path) -> tuple:
    return (
        ("db", source),
        ("wal", Path(str(source) + "-wal")),
        ("shm", Path(str(source) + "-shm")),
    )


def _ed_migrate_source_state(parts) -> dict:
    state = {}
    for role, path in parts:
        try:
            stat = path.stat()
        except FileNotFoundError:
            state[role] = None
            continue
        except OSError as exc:
            raise EdMigrateError(f"无法读取源库文件状态 {path}: {exc}") from exc
        state[role] = (stat.st_mtime_ns, stat.st_size)
    return state


def _ed_migrate_copy_file(src: Path, dst: Path) -> None:
    try:
        with open(src, "rb") as fin, open(dst, "wb") as fout:
            while True:
                chunk = fin.read(65536)
                if not chunk:
                    break
                fout.write(chunk)
            fout.flush()
            os.fsync(fout.fileno())
    except OSError as exc:
        raise EdMigrateError(f"拷贝源库失败 {src} → {dst}: {exc}") from exc


def _ed_migrate_snapshot_fingerprint(file_shas: dict) -> str:
    payload = json.dumps(
        file_shas, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _ed_migrate_build_snapshot(source: Path, tmpdir: Path) -> dict:
    parts = _ed_migrate_source_parts(source)
    steady = None
    attempts = 0
    for attempt in range(1, ED_MIGRATE_MAX_ATTEMPTS + 1):
        attempts = attempt
        before = _ed_migrate_source_state(parts)
        for role, path in parts:
            target = tmpdir / path.name
            try:
                target.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise EdMigrateError(f"清理临时副本失败 {target}: {exc}") from exc
        for role, path in parts:
            if before[role] is None:
                continue
            _ed_migrate_copy_file(path, tmpdir / path.name)
        after = _ed_migrate_source_state(parts)
        stable = before == after
        ed_migrate_trace(
            "copy_attempt", {"attempt": attempt, "steady": stable, "roles": sorted(before)}
        )
        if stable:
            steady = before
            break
    if steady is None:
        raise EdMigrateError(
            f"source 快照不稳定：源库三文件在 {ED_MIGRATE_MAX_ATTEMPTS} 次拷贝尝试内"
            "持续变更（(mtime_ns, size) 前后不一致）"
        )
    if steady["db"] is None:
        raise EdNotFoundError(f"source 数据库不存在: {source}")
    file_shas = {}
    for role, path in parts:
        copy_path = tmpdir / path.name
        file_shas[role] = file_sha256(copy_path) if copy_path.is_file() else None
    snapshot_sha = _ed_migrate_snapshot_fingerprint(file_shas)
    ed_migrate_trace(
        "snapshot_ready",
        {"attempts": attempts, "sha256": snapshot_sha, "files": dict(file_shas)},
    )
    return {
        "source": str(source),
        "db_copy": tmpdir / source.name,
        "attempts": attempts,
        "files": file_shas,
        "sha256": snapshot_sha,
    }


def _ed_migrate_check_integrity(db_path: Path) -> None:
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
    except sqlite3.Error as exc:
        raise EdMigrateError(f"无法打开快照副本做 integrity_check: {exc}") from exc
    try:
        rows = [tuple(row) for row in conn.execute("PRAGMA integrity_check").fetchall()]
    except sqlite3.Error as exc:
        raise EdMigrateError(f"快照副本 PRAGMA integrity_check 失败: {exc}") from exc
    finally:
        conn.close()
    if rows != [("ok",)]:
        detail = "; ".join(str(row) for row in rows[:3])
        raise EdMigrateError(f"快照副本 integrity_check 未通过: {detail}")


def _ed_migrate_load_rows(db_path: Path) -> tuple:
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
    except sqlite3.Error as exc:
        raise EdMigrateError(f"无法打开快照副本读取两表: {exc}") from exc
    conn.row_factory = sqlite3.Row
    try:
        prefs = conn.execute(
            "SELECT id, namespace, key, value, sensitive, status, created_at, updated_at "
            "FROM user_preferences ORDER BY id"
        ).fetchall()
        items = conn.execute(
            "SELECT id, session_experience_id, namespace, topic_key, title, "
            "one_line_summary, applicability, status, sensitive_fields, "
            "created_at, updated_at FROM experience_items ORDER BY id"
        ).fetchall()
    except sqlite3.Error as exc:
        raise EdMigrateError(
            "读取源库两表失败（仅允许 user_preferences / experience_items）: "
            f"{exc}"
        ) from exc
    finally:
        conn.close()
    return [dict(row) for row in prefs], [dict(row) for row in items]


def _ed_migrate_remove_tmpdir(tmpdir: Path) -> None:
    try:
        if tmpdir.exists():
            shutil.rmtree(str(tmpdir), ignore_errors=True)
    except OSError:
        pass


# ---- 行规范化与分类 ----


def _ed_migrate_is_sensitive_flag(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return int(value) == 1
    return _ed_migrate_text(value).strip().lower() in ("1", "true", "yes")


def _ed_migrate_normalize(pref_rows, item_rows) -> tuple:
    records = []
    inactive = {"preferences": 0, "experience_items": 0, "count": 0}
    for row in pref_rows:
        status = _ed_migrate_text(row.get("status")).strip()
        if status != "active":
            inactive["preferences"] += 1
            inactive["count"] += 1
            continue
        records.append(
            {
                "source": "user_preferences",
                "row_kind": "preference",
                "source_id": row.get("id"),
                "key": _ed_migrate_text(row.get("key")).strip(),
                "title": "",
                "value": _ed_migrate_text(row.get("value")),
                "applicability": "",
                "topic_key": "",
                "updated_at_raw": _ed_migrate_text(row.get("updated_at")),
                "updated_at": _ed_migrate_date(row.get("updated_at")),
                "sensitive_flag": _ed_migrate_is_sensitive_flag(row.get("sensitive")),
                "sensitive_fields": None,
            }
        )
    for row in item_rows:
        status = _ed_migrate_text(row.get("status")).strip()
        if status != "active":
            inactive["experience_items"] += 1
            inactive["count"] += 1
            continue
        topic_key = _ed_migrate_text(row.get("topic_key")).strip()
        records.append(
            {
                "source": "experience_items",
                "row_kind": "experience_item",
                "source_id": row.get("id"),
                "key": topic_key,
                "title": _ed_migrate_oneline(row.get("title")),
                "value": _ed_migrate_text(row.get("one_line_summary")),
                "applicability": _ed_migrate_text(row.get("applicability")),
                "topic_key": topic_key,
                "updated_at_raw": _ed_migrate_text(row.get("updated_at")),
                "updated_at": _ed_migrate_date(row.get("updated_at")),
                "sensitive_flag": False,
                "sensitive_fields": row.get("sensitive_fields"),
            }
        )
    records.sort(
        key=lambda rec: (rec["source"], _ed_migrate_row_sort_id(rec["source_id"]))
    )
    return records, inactive


def _ed_migrate_sensitive_reason(rec):
    if rec["sensitive_flag"]:
        return "sensitive_flag"
    raw_fields = rec.get("sensitive_fields")
    if raw_fields is not None:
        text = _ed_migrate_text(raw_fields).strip()
        if text not in ("", "[]"):
            return "sensitive_fields"
    haystacks = [rec["key"], rec["title"], rec["value"]]
    if rec["source"] == "experience_items":
        haystacks.append(rec["applicability"])
    for text in haystacks:
        match = ED_MIGRATE_SENSITIVE_RE.search(text or "")
        if match is not None:
            return f"sensitive_regex:{match.group(0).lower()}"
    return None


def _ed_migrate_extract_headings(text: str) -> list:
    headings = []
    for line in text.splitlines():
        match = _ED_MIGRATE_HEADING_RE.match(line)
        if match is None:
            continue
        heading = re.sub(r"\s+", " ", match.group(1)).strip().lower()
        if heading:
            headings.append(heading)
    return sorted(set(headings))


def _ed_migrate_load_agents(explicit):
    if explicit is not None:
        path = Path(str(explicit)).expanduser()
        if not path.is_file():
            raise EdInvalidInputError(f"--agents-md 文件不存在: {explicit}")
    else:
        path = Path.home().joinpath(*ED_MIGRATE_AGENTS_DEFAULT_PARTS)
    if not path.is_file():
        return {"path": str(path), "exists": False, "headings": []}
    try:
        raw = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise EdInvalidInputError(f"无法读取 AGENTS.md {path}: {exc}") from exc
    return {
        "path": str(path),
        "exists": True,
        "headings": _ed_migrate_extract_headings(raw),
    }


def _ed_migrate_load_topicdock(explicit):
    if explicit is not None:
        root = Path(str(explicit)).expanduser()
        if not root.is_dir():
            raise EdInvalidInputError(f"--topicdock-dir 不是目录: {explicit}")
        used = True
    else:
        root = Path.home() / ED_MIGRATE_TOPICDOCK_DEFAULT_DIRNAME
        used = root.is_dir() and (
            (root / "topics").is_dir() or (root / "topicdock.db").exists()
        )
    if not used:
        return {"path": str(root), "used": False, "topic_ids": []}
    ids = set()
    topics_dir = root / "topics"
    if topics_dir.is_dir():
        try:
            for entry in topics_dir.glob("*.md"):
                if entry.is_file():
                    ids.add(entry.name[:-3])
        except OSError as exc:
            raise EdInvalidInputError(
                f"读取 TopicDock topics 目录失败 {topics_dir}: {exc}"
            ) from exc
    return {"path": str(root), "used": True, "topic_ids": sorted(ids)}


def _ed_migrate_agents_dup(rec, headings) -> bool:
    key = rec["key"]
    for prefix in ED_MIGRATE_AGENTS_PREFIXES:
        if key.startswith(prefix):
            return True
    if not headings:
        return False
    candidates = [rec["key"], rec["title"]]
    if rec["source"] == "experience_items":
        candidates.append(rec["topic_key"])
    for cand in candidates:
        normalized = re.sub(r"\s+", " ", str(cand or "")).strip().lower()
        if len(normalized) < 2:
            continue
        for heading in headings:
            if len(heading) < 2:
                continue
            if heading in normalized or normalized in heading:
                return True
    return False


def _ed_migrate_oneshot_dup(rec, topicdock_ids) -> bool:
    key = rec["key"]
    if ED_MIGRATE_ONESHOT_KEY_RE.match(key):
        return True
    if key in ED_MIGRATE_ONESHOT_KEYS:
        return True
    if rec["source"] == "experience_items" and rec["topic_key"] in topicdock_ids:
        return True
    return False


def _ed_migrate_has_verdict_signal(rec) -> bool:
    haystacks = (rec["key"], rec["title"], rec["value"])
    for signal in ED_MIGRATE_VERDICT_SIGNALS:
        needle = signal.lower()
        for text in haystacks:
            if needle in (text or "").lower():
                return True
    return False


def _ed_migrate_route(rec):
    """C6 规范映射：返回 `(kind, doc_id, target_key, is_weight)` 或 None（未归类）。"""
    key = rec["key"]
    if key in ED_MIGRATE_WEIGHT_KEYS:
        return ("entity", "self", "body.weight", True)
    if key.startswith("profile."):
        return ("entity", "self", _ed_migrate_entry_key(key), False)
    if key in ED_MIGRATE_SELF_KEYS:
        return ("entity", "self", _ed_migrate_entry_key(key), False)
    if key.startswith("ski_level_") or key == "trip_origin":
        return ("entity", "family", _ed_migrate_entry_key(key), False)
    if key == "claude_code_access_context" or key.startswith("coding_agent_"):
        return ("entity", "env-local", _ed_migrate_entry_key(key), False)
    if _ed_migrate_has_verdict_signal(rec):
        return ("lesson", None, None, False)
    return None


def _ed_migrate_public_row(rec, extra=None) -> dict:
    row = {
        "source": rec["source"],
        "source_id": rec["source_id"],
        "key": rec["key"],
        "title": rec["title"],
    }
    if extra:
        row.update(extra)
    return row


def _ed_migrate_make_spec(rec, target_key: str, sensitivity: str) -> dict:
    if rec["source"] == "user_preferences":
        body = rec["value"]
    else:
        body = rec["value"] or rec["title"]
    return {
        "target_key": target_key,
        "body": body,
        "updated_at": rec["updated_at"],
        "order": (
            rec["updated_at_raw"],
            rec["source"],
            _ed_migrate_row_sort_id(rec["source_id"]),
        ),
        "source": rec["source"],
        "source_id": rec["source_id"],
        "source_key": rec["key"],
        "sensitivity": sensitivity,
    }


def _ed_migrate_make_lesson_spec(rec, sensitivity: str) -> dict:
    doc_id = _ed_migrate_lesson_id(rec)
    title = (
        _ed_migrate_oneline(rec["title"] or rec["key"] or f"迁移条目 {rec['source_id']}")
        or f"迁移条目 {rec['source_id']}"
    )
    body = rec["value"] or rec["title"] or rec["key"] or title
    applies = _ed_migrate_oneline(rec["applicability"]) or (
        f"迁移自 janus-memory（{rec['source']} #{rec['source_id']}）"
    )
    return {
        "doc_id": doc_id,
        "title": title[:200],
        "body": body,
        "applies_when": applies,
        "updated_at": rec["updated_at"],
        "sensitivity": sensitivity,
        "source": rec["source"],
        "source_id": rec["source_id"],
        "source_key": rec["key"],
    }


def _ed_migrate_weight_merge(weight_specs) -> object:
    if not weight_specs:
        return None
    ordered = sorted(weight_specs, key=lambda spec: spec["order"])

    def info(spec):
        return {
            "source": spec["source"],
            "source_id": spec["source_id"],
            "source_key": spec["source_key"],
            "updated_at": spec["updated_at"],
        }

    return {
        "target_relpath": "entities/self.md",
        "target_key": "body.weight",
        "reason": ED_MIGRATE_IDENTITY_REASON,
        "active": info(ordered[-1]),
        "sunk": [info(spec) for spec in ordered[:-1]],
    }


def _ed_migrate_classify(
    records, *, include_sensitive: bool, headings, topicdock_ids, inactive
) -> dict:
    sensitive_opt_in = []
    covered = []
    ephemeral = []
    unclassified = []
    weight_specs = []
    entity_specs = {}
    lesson_specs = []
    for rec in records:
        sens_reason = _ed_migrate_sensitive_reason(rec)
        if sens_reason is not None:
            entry = _ed_migrate_public_row(
                rec, {"reason": sens_reason, "imported": bool(include_sensitive)}
            )
            sensitive_opt_in.append(entry)
            if include_sensitive:
                if rec["source"] == "user_preferences":
                    spec = _ed_migrate_make_spec(
                        rec,
                        _ed_migrate_entry_key(rec["key"]),
                        "private",
                    )
                    entity_specs.setdefault(
                        ED_MIGRATE_SENSITIVE_TARGET_DOC, []
                    ).append(spec)
                    entry["target"] = (
                        f"entities/{ED_MIGRATE_SENSITIVE_TARGET_DOC}.md"
                    )
                else:
                    lesson = _ed_migrate_make_lesson_spec(rec, "private")
                    lesson_specs.append(lesson)
                    entry["target"] = f"lessons/{lesson['doc_id']}.md"
            continue
        if _ed_migrate_agents_dup(rec, headings):
            covered.append(
                _ed_migrate_public_row(rec, {"reason": "covered_by_agents_md"})
            )
            continue
        if _ed_migrate_oneshot_dup(rec, topicdock_ids):
            ephemeral.append(
                _ed_migrate_public_row(rec, {"reason": "ephemeral_or_topicdock"})
            )
            continue
        route = _ed_migrate_route(rec)
        if route is None:
            unclassified.append(
                _ed_migrate_public_row(rec, {"reason": "unclassified_review"})
            )
            continue
        if route[0] == "entity":
            _kind, doc_id, target_key, is_weight = route
            spec = _ed_migrate_make_spec(rec, target_key, "normal")
            entity_specs.setdefault(doc_id, []).append(spec)
            if is_weight:
                weight_specs.append(spec)
        else:
            lesson_specs.append(_ed_migrate_make_lesson_spec(rec, "normal"))
    return {
        "sensitive_opt_in": sensitive_opt_in,
        "covered_by_agents_md": covered,
        "ephemeral_or_topicdock": ephemeral,
        "unclassified_review": unclassified,
        "inactive": inactive,
        "weight_merge": _ed_migrate_weight_merge(weight_specs),
        "entity_specs": entity_specs,
        "lesson_specs": lesson_specs,
    }


# ---- 目标文档规划（实体合并 / 课程创建；先读现态 base_sha） ----


def _ed_migrate_entry_identity(entry) -> tuple:
    return (
        entry.key,
        entry.when,
        entry.updated_at,
        entry.source,
        entry.origin,
        entry.sensitivity,
        entry.status,
        entry.freshness,
        entry.valid_until,
        entry.body,
    )


def _ed_migrate_history_identity(record) -> tuple:
    return (
        record.key,
        record.when,
        record.updated_at,
        record.reason,
        record.body,
        record.source,
        record.origin,
        record.sensitivity,
        record.status,
        record.freshness,
        record.valid_until,
    )


def _ed_migrate_spec_entry(spec) -> EdEntry:
    return validate_entry(
        EdEntry(
            key=spec["target_key"],
            updated_at=spec["updated_at"],
            when="",
            source="stated",
            origin="migrated",
            sensitivity=spec["sensitivity"],
            status="active",
            freshness="evergreen",
            valid_until="none",
            body=spec["body"],
        )
    )


def _ed_migrate_planned_entry_row(spec, role: str) -> dict:
    row = {
        "target_key": spec["target_key"],
        "role": role,
        "source": spec["source"],
        "source_id": spec["source_id"],
        "source_key": spec["source_key"],
        "updated_at": spec["updated_at"],
        "sensitivity": spec["sensitivity"],
    }
    if role == "history":
        row["reason"] = ED_MIGRATE_IDENTITY_REASON
    return row


def _ed_migrate_build_entity(store: EdStore, doc_id: str, specs) -> tuple:
    relpath = f"entities/{doc_id}.md"
    path = store.entities_dir / f"{doc_id}.md"
    exists = path.is_file()
    base_sha = file_sha256(path) if exists else None
    if exists:
        doc = read_entity_doc(store, doc_id)
    else:
        doc = EdEntityDoc(
            id=doc_id,
            title=ED_MIGRATE_ENTITY_TITLES[doc_id],
            updated_at=ed_today(),
            sensitivity="normal",
        )
    target_sensitivity = (
        "private" if doc_id == ED_MIGRATE_SENSITIVE_TARGET_DOC else doc.sensitivity
    )
    active = list(doc.active)
    history = list(doc.history)
    history_ids = {_ed_migrate_history_identity(record) for record in history}
    changed = not exists
    max_date = doc.updated_at

    def push_history(record) -> None:
        nonlocal changed
        ident = _ed_migrate_history_identity(record)
        if ident in history_ids:
            return
        history_ids.add(ident)
        history.append(record)
        changed = True

    groups = {}
    for spec in specs:
        groups.setdefault(spec["target_key"], []).append(spec)
    planned_entries = []
    for target_key in sorted(groups):
        ordered = sorted(groups[target_key], key=lambda spec: spec["order"])
        latest_spec = ordered[-1]
        latest_entry = _ed_migrate_spec_entry(latest_spec)
        if latest_entry.updated_at > max_date:
            max_date = latest_entry.updated_at
        idx = next(
            (
                i
                for i, entry in enumerate(active)
                if entry.key == target_key and entry.when == ""
            ),
            None,
        )
        if idx is None:
            active.append(latest_entry)
            changed = True
        else:
            existing = active[idx]
            if _ed_migrate_entry_identity(existing) != _ed_migrate_entry_identity(
                latest_entry
            ):
                if latest_entry.updated_at > existing.updated_at:
                    push_history(
                        history_record_from_entry(existing, ED_MIGRATE_IDENTITY_REASON)
                    )
                    active[idx] = latest_entry
                    changed = True
                else:
                    push_history(
                        history_record_from_entry(
                            latest_entry, ED_MIGRATE_IDENTITY_REASON
                        )
                    )
        planned_entries.append(_ed_migrate_planned_entry_row(latest_spec, "active"))
        for old_spec in ordered[:-1]:
            old_entry = _ed_migrate_spec_entry(old_spec)
            push_history(
                history_record_from_entry(old_entry, ED_MIGRATE_IDENTITY_REASON)
            )
            planned_entries.append(_ed_migrate_planned_entry_row(old_spec, "history"))
    post_text = None
    if changed:
        if exists:
            updated_at = max(doc.updated_at, max_date)
        else:
            updated_at = max_date or ed_today()
        working = replace(
            doc,
            active=active,
            history=history,
            updated_at=updated_at,
            sensitivity=target_sensitivity,
        )
        post_text = render_entity_text(working)
    change = None
    if post_text is not None:
        change = EdFileChange(
            relpath=relpath,
            kind=ED_FILE_KIND_REPLACE if exists else ED_FILE_KIND_CREATE,
            expected_sha=base_sha if exists else None,
            post_text=post_text,
        )
    target = {
        "relpath": relpath,
        "kind": "entity",
        "doc_id": doc_id,
        "title": doc.title if exists else ED_MIGRATE_ENTITY_TITLES[doc_id],
        "sensitivity": target_sensitivity,
        "entries": planned_entries,
    }
    return change, base_sha, target


def _ed_migrate_build_lesson(store: EdStore, spec) -> tuple:
    doc_id = spec["doc_id"]
    relpath = f"lessons/{doc_id}.md"
    path = store.lessons_dir / f"{doc_id}.md"
    exists = path.is_file()
    base_sha = file_sha256(path) if exists else None
    lesson = validate_lesson(
        EdLesson(
            id=doc_id,
            title=spec["title"],
            updated_at=spec["updated_at"],
            domain=ED_MIGRATE_LESSON_DOMAIN,
            status="active",
            source="stated",
            origin="migrated",
            sensitivity=spec["sensitivity"],
            applies_when=spec["applies_when"],
            lesson=spec["body"],
        )
    )
    post_text = render_lesson_text(lesson)
    change = None
    if exists:
        if file_sha256(path) != hashlib.sha256(post_text.encode("utf-8")).hexdigest():
            raise EdInvalidInputError(
                f"目标 lesson 已存在且内容不同，拒绝覆盖: {relpath}"
            )
    else:
        change = EdFileChange(
            relpath=relpath,
            kind=ED_FILE_KIND_CREATE,
            expected_sha=None,
            post_text=post_text,
        )
    target = {
        "relpath": relpath,
        "kind": "lesson",
        "doc_id": doc_id,
        "title": spec["title"],
        "domain": ED_MIGRATE_LESSON_DOMAIN,
        "sensitivity": spec["sensitivity"],
        "origin": "migrated",
        "source": spec["source"],
        "source_id": spec["source_id"],
        "key": spec["source_key"],
    }
    return change, base_sha, target


def _ed_migrate_plan_targets(store: EdStore, entity_specs, lesson_specs) -> tuple:
    changes = []
    base_shas = {}
    targets = []
    for doc_id in ED_MIGRATE_ENTITY_ORDER:
        specs = entity_specs.get(doc_id)
        if not specs:
            continue
        change, base_sha, target = _ed_migrate_build_entity(store, doc_id, specs)
        base_shas[target["relpath"]] = base_sha
        targets.append(target)
        if change is not None:
            changes.append(change)
    for spec in sorted(lesson_specs, key=lambda item: item["doc_id"]):
        change, base_sha, target = _ed_migrate_build_lesson(store, spec)
        base_shas[target["relpath"]] = base_sha
        targets.append(target)
        if change is not None:
            changes.append(change)
    targets.sort(key=lambda item: item["relpath"])
    changes.sort(key=lambda item: item.relpath)
    return changes, base_shas, targets


def _ed_migrate_planned_public(changes) -> list:
    planned = []
    for change in changes:
        post_sha = None
        if change.post_text is not None:
            post_sha = hashlib.sha256(change.post_text.encode("utf-8")).hexdigest()
        planned.append(
            {
                "relpath": change.relpath,
                "kind": change.kind,
                "expected_sha": change.expected_sha,
                "post_sha256": post_sha,
            }
        )
    return planned


# ---- 计划构建（只读；临时副本 try/finally 必删） ----


def ed_migrate_plan(
    store: EdStore,
    source,
    *,
    include_sensitive: bool = False,
    agents_md=None,
    topicdock_dir=None,
) -> dict:
    """构建确定性迁移计划：源库快照 → 分类 → 目标变更规划 + 绑定内容的 plan_token。

    纯只读（源库与 store 均零写盘）；临时副本在 finally 中必删。
    """
    require_initialized(store)
    source_path = Path(str(source)).expanduser()
    if not source_path.is_file():
        raise EdNotFoundError(f"source 数据库不存在: {source_path}")
    try:
        source_path = source_path.resolve()
    except OSError:
        pass
    agents_ctx = _ed_migrate_load_agents(agents_md)
    topicdock_ctx = _ed_migrate_load_topicdock(topicdock_dir)
    headings = list(agents_ctx["headings"])
    topicdock_ids = set(topicdock_ctx["topic_ids"])
    tmpdir = None
    try:
        tmpdir = Path(tempfile.mkdtemp(prefix=ED_MIGRATE_TMP_PREFIX))
        ed_migrate_trace(
            "tempdir_created",
            {"path": str(tmpdir), "mode": oct(tmpdir.stat().st_mode & 0o777)},
        )
        snapshot = _ed_migrate_build_snapshot(source_path, tmpdir)
        _ed_migrate_check_integrity(snapshot["db_copy"])
        ed_migrate_trace("integrity_ok", {"sha256": snapshot["sha256"]})
        pref_rows, item_rows = _ed_migrate_load_rows(snapshot["db_copy"])
        ed_migrate_trace(
            "rows_loaded",
            {"preferences": len(pref_rows), "experience_items": len(item_rows)},
        )
        records, inactive = _ed_migrate_normalize(pref_rows, item_rows)
    finally:
        if tmpdir is not None:
            _ed_migrate_remove_tmpdir(tmpdir)
        ed_migrate_trace(
            "snapshot_deleted",
            {"path": str(tmpdir) if tmpdir is not None else None},
        )
    classified = _ed_migrate_classify(
        records,
        include_sensitive=bool(include_sensitive),
        headings=headings,
        topicdock_ids=topicdock_ids,
        inactive=inactive,
    )
    entity_specs = classified.pop("entity_specs")
    lesson_specs = classified.pop("lesson_specs")
    weight_merge = classified["weight_merge"]
    changes, base_shas, targets = _ed_migrate_plan_targets(
        store, entity_specs, lesson_specs
    )
    planned = _ed_migrate_planned_public(changes)
    public_agents = {
        "path": agents_ctx["path"],
        "exists": bool(agents_ctx["exists"]),
        "heading_count": len(headings),
    }
    public_topicdock = {
        "path": topicdock_ctx["path"],
        "used": bool(topicdock_ctx["used"]),
        "topic_count": len(topicdock_ctx["topic_ids"]),
    }
    topicdock_ids_sha = hashlib.sha256(
        json.dumps(
            sorted(topicdock_ids), ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()
    core = {
        "schema_version": ED_MIGRATE_SCHEMA_VERSION,
        "snapshot_sha256": snapshot["sha256"],
        "include_sensitive": bool(include_sensitive),
        "agents_md_headings": headings,
        "topicdock_topic_ids_sha256": topicdock_ids_sha,
        "sensitive_opt_in": classified["sensitive_opt_in"],
        "covered_by_agents_md": classified["covered_by_agents_md"],
        "ephemeral_or_topicdock": classified["ephemeral_or_topicdock"],
        "unclassified_review": classified["unclassified_review"],
        "inactive": inactive,
        "weight_merge": weight_merge,
        "mapped": {"targets": targets},
        "base_shas": base_shas,
        "planned_changes": planned,
    }
    plan_token = _ed_plan_token(core)
    counts = {
        "sensitive_opt_in": len(classified["sensitive_opt_in"]),
        "covered_by_agents_md": len(classified["covered_by_agents_md"]),
        "ephemeral_or_topicdock": len(classified["ephemeral_or_topicdock"]),
        "unclassified_review": len(classified["unclassified_review"]),
        "inactive": inactive["count"],
        "mapped_entities": sum(1 for item in targets if item["kind"] == "entity"),
        "mapped_entity_entries": sum(
            len(item.get("entries", []))
            for item in targets
            if item["kind"] == "entity"
        ),
        "mapped_lessons": sum(1 for item in targets if item["kind"] == "lesson"),
        "planned_changes": len(planned),
    }
    return {
        "plan_token": plan_token,
        "source": str(source_path),
        "source_snapshot": {
            "sha256": snapshot["sha256"],
            "files": dict(snapshot["files"]),
            "attempts": snapshot["attempts"],
            "integrity_check": "ok",
        },
        "include_sensitive": bool(include_sensitive),
        "agents_md": public_agents,
        "topicdock": public_topicdock,
        "sensitive_opt_in": classified["sensitive_opt_in"],
        "covered_by_agents_md": classified["covered_by_agents_md"],
        "ephemeral_or_topicdock": classified["ephemeral_or_topicdock"],
        "unclassified_review": classified["unclassified_review"],
        "inactive": inactive,
        "weight_merge": weight_merge,
        "mapped": {"targets": targets},
        "planned_changes": planned,
        "base_shas": base_shas,
        "counts": counts,
        "_changes": changes,
    }


# ---- 落盘（token 校验 + 一次守卫写提交） ----


def ed_migrate_apply(
    store: EdStore,
    plan: dict,
    plan_token,
    *,
    no_map_sync: bool = False,
) -> dict:
    """按计划落盘：先校验内容绑定 plan_token（失配 → STALE_BASE exit 4 零写盘），
    再经既有守卫写框架一次性提交全部分目标变更（单 plan、单 undo 提交集；
    `rollback_on_failure=True` 保证任一目标写入失败后按快照前像整体回滚，
    全部目标文档与 store 字节回到 pre-apply 状态）。"""
    require_initialized(store)
    if not isinstance(plan_token, str) or not plan_token.strip():
        raise EdInvalidInputError("缺少 migrate-janus plan_token")
    expected = plan.get("plan_token")
    if not isinstance(expected, str) or plan_token.strip() != expected:
        raise EdStaleBaseError(
            "STALE_BASE: migrate-janus plan_token 与当前快照/分类计划不符，请重新 --dry-run"
        )
    ed_migrate_trace("token_verified", {"plan_token": expected[:16]})
    changes = list(plan.get("_changes") or [])
    if changes:
        result = ed_apply_guarded_write(
            store,
            "migrate-janus",
            changes,
            origin="migrated",
            base_sha=None,
            no_map_sync=no_map_sync,
            rollback_on_failure=True,
        )
    else:
        prep = ed_apply_migration_refresh(store, no_map_sync=no_map_sync)
        result = {
            "files": [],
            "undo_entry_id": None,
            "undo_state": None,
            "map_refreshed": bool(prep.get("map_refreshed", False)),
        }
    return result


# ---- CLI 处理器（migrate-janus） ----


def ed_cmd_migrate_janus(args):
    """`migrate-janus --source <db> [--dry-run | --apply --plan-token <tok>]`。"""
    store = _ed_cmd_store(args)
    dry_run = bool(getattr(args, "dry_run", False))
    apply_flag = bool(getattr(args, "apply", False))
    plan_token = getattr(args, "plan_token", None)
    if dry_run and apply_flag:
        raise EdUsageError("migrate-janus --dry-run 与 --apply 互斥")
    if plan_token is not None and not apply_flag:
        raise EdUsageError("migrate-janus --plan-token 仅与 --apply 同用")
    if apply_flag and not plan_token:
        raise EdUsageError(
            "migrate-janus --apply 需要 --plan-token <tok>（先 --dry-run 获取）"
        )
    source = getattr(args, "source", None)
    if not isinstance(source, str) or not source.strip():
        raise EdUsageError("migrate-janus 需要 --source <memory.sqlite3>")
    require_initialized(store)
    no_map_sync = _ed_cmd_no_map_sync(args)
    plan = ed_migrate_plan(
        store,
        source,
        include_sensitive=bool(getattr(args, "include_sensitive", False)),
        agents_md=getattr(args, "agents_md", None),
        topicdock_dir=getattr(args, "topicdock_dir", None),
    )
    payload = {
        "schema_version": EXPERIENCEDOCK_SCHEMA_VERSION,
        "status": "OK",
        "command": "migrate-janus",
        "op": "migrate-janus",
        "store_root": str(store.root),
        "source": plan["source"],
        "source_snapshot": plan["source_snapshot"],
        "include_sensitive": plan["include_sensitive"],
        "agents_md": plan["agents_md"],
        "topicdock": plan["topicdock"],
        "sensitive_opt_in": plan["sensitive_opt_in"],
        "covered_by_agents_md": plan["covered_by_agents_md"],
        "ephemeral_or_topicdock": plan["ephemeral_or_topicdock"],
        "unclassified_review": plan["unclassified_review"],
        "inactive": plan["inactive"],
        "weight_merge": plan["weight_merge"],
        "mapped": plan["mapped"],
        "planned_changes": plan["planned_changes"],
        "base_shas": dict(plan["base_shas"]),
        "counts": dict(plan["counts"]),
        "plan_token": plan["plan_token"],
    }
    if not apply_flag:
        payload.update(
            {
                "mode": "dry-run",
                "dry_run": True,
                "applied": False,
                "origin": None,
                "undo_entry_id": None,
                "undo_state": None,
                "undo_slots_created": 0,
                "map_refreshed": False,
                "file_sha256": None,
                "files": [],
                "affected_docs": [],
            }
        )
        return payload, EXIT_OK
    result = ed_migrate_apply(store, plan, plan_token, no_map_sync=no_map_sync)
    files = []
    for item in result.get("files", []):
        relpath = item["relpath"]
        path = store.root / relpath
        files.append(
            {
                "relpath": relpath,
                "kind": item.get("kind"),
                "file_sha256": file_sha256(path) if path.is_file() else None,
            }
        )
    primary_sha = next(
        (item["file_sha256"] for item in files if item["file_sha256"] is not None),
        None,
    )
    payload["counts"]["written_files"] = len(files)
    payload.update(
        {
            "mode": "apply",
            "dry_run": False,
            "applied": True,
            "origin": "migrated",
            "undo_entry_id": result.get("undo_entry_id"),
            "undo_state": result.get("undo_state"),
            "undo_slots_created": 1 if result.get("undo_entry_id") is not None else 0,
            "map_refreshed": bool(result.get("map_refreshed", False)),
            "file_sha256": primary_sha,
            "files": files,
            "affected_docs": [item["relpath"] for item in files],
        }
    )
    return payload, EXIT_OK


# ---- 人类模式格式化 ----


def _ed_format_migrate_human(payload: dict) -> list:
    lines = [f"存储根: {payload.get('store_root', '')}"]
    lines.append(
        f"模式: {'落盘（apply）' if payload.get('mode') == 'apply' else '干跑（dry-run）'}"
    )
    lines.append(f"源库: {payload.get('source', '')}")
    snapshot = payload.get("source_snapshot") or {}
    lines.append(
        f"快照 SHA-256: {snapshot.get('sha256', '')}"
        f"（integrity_check={snapshot.get('integrity_check', '')}，"
        f"尝试 {snapshot.get('attempts', 0)} 次）"
    )
    counts = payload.get("counts") or {}
    for label, key in (
        ("敏感候补（sensitive_opt_in）", "sensitive_opt_in"),
        ("AGENTS.md 重复", "covered_by_agents_md"),
        ("一次性/topicdock 重复", "ephemeral_or_topicdock"),
        ("未归类待复核（unclassified_review）", "unclassified_review"),
        ("非活跃跳过（inactive）", "inactive"),
        ("映射实体", "mapped_entities"),
        ("映射实体条目", "mapped_entity_entries"),
        ("映射课程", "mapped_lessons"),
        ("计划变更文件", "planned_changes"),
    ):
        lines.append(f"{label}: {counts.get(key, 0)}")
    weight = payload.get("weight_merge")
    if isinstance(weight, dict):
        active = weight.get("active") or {}
        lines.append(
            f"体重合并生效: {active.get('source_key')} → {weight.get('target_key')}"
            f"（updated_at={active.get('updated_at')}）"
        )
        for item in weight.get("sunk") or []:
            lines.append(
                f"  沉底 History: {item.get('source_key')}"
                f"（updated_at={item.get('updated_at')}）"
            )
    for item in payload.get("sensitive_opt_in") or []:
        lines.append(
            f"  敏感候补: [{item.get('source')}#{item.get('source_id')}] "
            f"{item.get('key')}（{item.get('reason')}）"
        )
    for item in payload.get("unclassified_review") or []:
        label = item.get("title") or ""
        line = (
            f"  未归类: [{item.get('source')}#{item.get('source_id')}] "
            f"{item.get('key')}"
        )
        if label:
            line += f" {label}"
        lines.append(line)
    if payload.get("plan_token"):
        lines.append(f"plan_token: {payload.get('plan_token')}")
    if payload.get("mode") == "apply":
        lines.append(
            f"undo 状态: {payload.get('undo_state') or '无'}"
            f"（新建槽位 {payload.get('undo_slots_created', 0)}）"
        )
        files = payload.get("files") or []
        if files:
            lines.append(f"已写文件（{len(files)}）:")
            for item in files:
                lines.append(
                    f"  - {item.get('relpath')} [{item.get('kind')}] "
                    f"file_sha256={item.get('file_sha256')}"
                )
    lines.append(f"地图刷新: {_ed_yes_no(payload.get('map_refreshed'))}")
    return lines
