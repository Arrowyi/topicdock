# ===================== L5: Sync Hook (session watermark recorder & GC) =====================
"""引擎侧会话水位记录器与白名单 GC（design M3/C2）。

- 记录器在 `store.exclusive_lock()` 释放之后调用，只写用户状态缓存，不触 store。
- 每会话 `FileLock(<wm>.json.lock)` 有界阻塞（≤250ms，10ms 步长），超时 fail-open
  跳过并递增 `<state_dir>/recorder-metrics.json` 的 `skip_count`。
- 水位 JSON `"v": 1` 经 `atomic_write_text_unique` 写出；持锁内**最后记录者胜**。
- 写路径 base 相等规则：读/新建 `unverified: false`；修改写仅当本会话既有水位与
  写的 base 完全一致（hop_id/rev_oid 精确 + base_sha 走 `_cas_prefix` 前缀语义）
  才 `unverified: false`，否则 `unverified: true`。
- 同会话 `td k save` / `td k merge` 严格单条目刷新 `known_bound_k`（只用刚写入修订
  自身的签名，绝不从 DB 全量重算）；只把刚写入 `extends` 边的 `src_k_uid` 追加进
  mounted knowledge 目标的 `known_extensions`。
"""

import time

_WATERMARK_FILE_RE = re.compile(r"^[a-z0-9-]+-[0-9a-f]{16}\.json$")
_WATERMARK_LOCK_RE = re.compile(r"^[a-z0-9-]+-[0-9a-f]{16}\.json\.lock$")
_WATERMARK_MAX_AGE_SECONDS = 30 * 24 * 60 * 60
_WATERMARK_MAX_FILES = 200
_RECORDER_LOCK_BUDGET_SECONDS = 0.25
_RECORDER_LOCK_STEP_SECONDS = 0.01
_METRICS_FILE_NAME = "recorder-metrics.json"
_MANAGED_HOOKS_FILE_NAME = "managed-hooks.json"
_WATERMARK_UID_RE = re.compile(r"^[0-9a-f]{32}$")


def _watermark_file_name(client: str, session_id: str) -> str:
    """`<client>-<sha256(session_id)[:16]>.json`（client 归一为 [a-z0-9-]）。"""
    digest = hashlib.sha256(str(session_id).encode("utf-8")).hexdigest()[:16]
    slug = re.sub(r"[^a-z0-9-]+", "-", str(client or "generic").strip().lower())
    slug = slug.strip("-") or "generic"
    return f"{slug}-{digest}.json"


def _session_recorder_keys() -> list:
    """双环境变量规则：只有 OPENCODE → opencode；只有 TOPICDOCK → client/generic；两者 → 两键。"""
    keys: list = []
    opencode_session = str(os.environ.get("OPENCODE_SESSION_ID") or "")
    topicdock_session = str(os.environ.get("TOPICDOCK_SESSION_ID") or "")
    if opencode_session:
        keys.append(("opencode", opencode_session))
    if topicdock_session:
        client = str(os.environ.get("TOPICDOCK_CLIENT") or "generic")
        keys.append((client, topicdock_session))
    return keys


def _load_json_object(path: Path) -> dict:
    """宽容读取 JSON 对象；缺失/损坏/非对象 → 空 dict。"""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json_unique(path: Path, payload: dict) -> None:
    atomic_write_text_unique(
        path, json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    )


def _bump_recorder_skip(state_dir: Path) -> None:
    """fail-open 递增 `skip_count`；任何 IO 错误静默吞掉。"""
    try:
        path = Path(state_dir) / _METRICS_FILE_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        data = _load_json_object(path)
        try:
            count = int(data.get("skip_count", 0) or 0)
        except (TypeError, ValueError):
            count = 0
        _write_json_unique(
            path,
            {"v": 1, "skip_count": count + 1, "last_skip_at": _utc_now()},
        )
    except BaseException:
        pass


def _acquire_bounded(lock_path: Path) -> FileLock | None:
    """有界阻塞获取排他文件锁；超预算返回 None（调用方 fail-open）。"""
    deadline = time.monotonic() + _RECORDER_LOCK_BUDGET_SECONDS
    while True:
        lock = FileLock(lock_path, shared=False)
        try:
            return lock.acquire(blocking=False)
        except OSError:
            pass
        if time.monotonic() >= deadline:
            return None
        time.sleep(_RECORDER_LOCK_STEP_SECONDS)


def _sanitize_bound_map(raw) -> dict:
    """known_bound_k 归一：仅 32-hex uid 键 + `{"rev_oid": str}` 值。"""
    clean: dict = {}
    if not isinstance(raw, dict):
        return clean
    for uid, signature in raw.items():
        uid = str(uid)
        if _WATERMARK_UID_RE.fullmatch(uid) is None:
            continue
        rev_oid = ""
        if isinstance(signature, dict):
            rev_oid = str(signature.get("rev_oid") or "")
        clean[uid] = {"rev_oid": rev_oid}
    return clean


def _sanitize_uid_list(raw) -> list:
    seen: list = []
    for uid in raw or []:
        uid = str(uid)
        if _WATERMARK_UID_RE.fullmatch(uid) is None:
            continue
        if uid not in seen:
            seen.append(uid)
    return seen


def _topic_base_matches(prior, base_hop, base_sha_prefix,
                        base_head_hop=None) -> bool:
    """修改写 base 相等规则（topic）：head_hop 精确 + base_sha 前缀语义。

    `--fork-as` 祖先分叉（base_hop != 源当前 head）只比较 base_hop；仅当
    base_hop == 源 head 时才追加 base_sha 的 `_cas_prefix` 检查（design C2(3)）。
    """
    if not isinstance(prior, dict):
        return False
    if str(prior.get("head_hop", "")) != str(base_hop or ""):
        return False
    if base_head_hop is not None and str(base_hop or "") != str(base_head_hop):
        return True
    return _cas_prefix(str(base_sha_prefix or ""), str(prior.get("base_sha", "")))


def _knowledge_base_matches(prior, base_rev_oid, base_sha_prefix) -> bool:
    """修改写 base 相等规则（knowledge）：head_rev_oid 精确 + base_sha 前缀语义。"""
    if not isinstance(prior, dict):
        return False
    if str(prior.get("head_rev_oid", "")) != str(base_rev_oid or ""):
        return False
    return _cas_prefix(str(base_sha_prefix or ""), str(prior.get("base_sha", "")))


def _mark_active(mapping: dict, active_key) -> None:
    for key, entry in mapping.items():
        if isinstance(entry, dict):
            entry["active"] = key == active_key


def _apply_active_marker(topics_map: dict, knowledge_map: dict, topics, knowledge) -> None:
    """最后一次带 active 的记录成为唯一 active 实体（其余降为 background）。"""
    active = None
    for update in topics or []:
        if update.get("active"):
            active = ("topic", str(update.get("topic_id") or ""))
    for update in knowledge or []:
        if update.get("active"):
            active = ("knowledge", str(update.get("k_uid") or ""))
    if active is None:
        return
    kind, key = active
    for topic_id, entry in topics_map.items():
        if isinstance(entry, dict):
            entry["active"] = kind == "topic" and topic_id == key
    for k_uid, entry in knowledge_map.items():
        if isinstance(entry, dict):
            entry["active"] = kind == "knowledge" and k_uid == key


def _merge_topic_updates(topics_map: dict, updates) -> None:
    now = _utc_now()
    for update in updates or []:
        topic_id = str(update.get("topic_id") or "")
        if not topic_id:
            continue
        prior = topics_map.get(topic_id)
        mode = str(update.get("mode") or "read")
        if mode == "modify":
            compare_key = str(update.get("base_topic_id") or topic_id)
            compare_prior = topics_map.get(compare_key)
            matched = _topic_base_matches(
                compare_prior,
                update.get("base_hop"),
                update.get("base_sha_prefix"),
                update.get("base_head_hop"),
            )
            # 已 unverified 的实体只能由读命令（mode=read）重新认证，写不会清除指针。
            unverified = (not matched) or bool(
                isinstance(prior, dict) and prior.get("unverified")
            )
        else:  # read / create
            unverified = False
        entry = dict(prior) if isinstance(prior, dict) else {}
        entry["head_hop"] = str(update.get("head_hop") or "")
        entry["base_sha"] = str(update.get("base_sha") or "")
        entry["unverified"] = bool(unverified)
        entry["seen_at"] = now
        if update.get("known_bound_k") is not None:
            entry["known_bound_k"] = _sanitize_bound_map(update.get("known_bound_k"))
        else:
            entry.setdefault("known_bound_k", {})
        topics_map[topic_id] = entry


def _mark_active_in_knowledge(knowledge_map, active_key) -> None:
    if not isinstance(knowledge_map, dict):
        return
    for key, entry in knowledge_map.items():
        if isinstance(entry, dict):
            entry["active"] = key == active_key


def _merge_knowledge_updates(knowledge_map: dict, updates) -> None:
    now = _utc_now()
    for update in updates or []:
        k_uid = str(update.get("k_uid") or "")
        if _WATERMARK_UID_RE.fullmatch(k_uid) is None:
            continue
        prior = knowledge_map.get(k_uid)
        mode = str(update.get("mode") or "read")
        if mode == "modify":
            matched = _knowledge_base_matches(
                prior,
                update.get("base_rev_oid"),
                update.get("base_sha_prefix"),
            )
            unverified = (not matched) or bool(
                isinstance(prior, dict) and prior.get("unverified")
            )
        else:
            unverified = False
        entry = dict(prior) if isinstance(prior, dict) else {}
        entry["k_slug"] = str(update.get("k_slug") or "")
        entry["head_rev_oid"] = str(update.get("head_rev_oid") or "")
        entry["base_sha"] = str(update.get("base_sha") or "")
        entry["unverified"] = bool(unverified)
        entry["seen_at"] = now
        if update.get("known_extensions") is not None:
            entry["known_extensions"] = _sanitize_uid_list(
                update.get("known_extensions")
            )
        else:
            entry.setdefault("known_extensions", [])
        knowledge_map[k_uid] = entry


def _apply_bound_refresh(topics_map: dict, bound_refresh) -> None:
    """严格单条目刷新：只改指定 k_uid 的签名，不重算整张 map。"""
    if not isinstance(bound_refresh, dict):
        return
    for k_uid, spec in bound_refresh.items():
        k_uid = str(k_uid)
        if _WATERMARK_UID_RE.fullmatch(k_uid) is None or not isinstance(spec, dict):
            continue
        sig = spec.get("sig") if isinstance(spec.get("sig"), dict) else {}
        signature = {"rev_oid": str(sig.get("rev_oid") or "")}
        for topic_id in spec.get("topics") or []:
            topic_id = str(topic_id)
            entry = topics_map.get(topic_id)
            if not isinstance(entry, dict):
                continue
            bound = entry.get("known_bound_k")
            if not isinstance(bound, dict):
                bound = {}
            bound[k_uid] = signature
            entry["known_bound_k"] = bound


def _apply_extensions_append(knowledge_map: dict, extensions) -> None:
    for pair in extensions or []:
        try:
            src_uid, dst_uid = pair
        except (TypeError, ValueError):
            continue
        src_uid, dst_uid = str(src_uid), str(dst_uid)
        if src_uid == dst_uid:
            continue
        if _WATERMARK_UID_RE.fullmatch(src_uid) is None:
            continue
        entry = knowledge_map.get(dst_uid)
        if not isinstance(entry, dict):
            continue
        known = _sanitize_uid_list(entry.get("known_extensions"))
        if src_uid not in known:
            known.append(src_uid)
        entry["known_extensions"] = known


def _record_for_key(store, client: str, session_id: str, *, topics, knowledge,
                    bound_refresh, extensions) -> None:
    wm_dir = resolve_watermark_dir()
    try:
        wm_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        _bump_recorder_skip(resolve_state_dir())
        return
    wm_path = wm_dir / _watermark_file_name(client, session_id)
    lock = _acquire_bounded(wm_path.with_name(wm_path.name + ".lock"))
    if lock is None:
        _bump_recorder_skip(resolve_state_dir())
        return
    try:
        data = _load_json_object(wm_path)
        topics_map = data.get("topics")
        if not isinstance(topics_map, dict):
            topics_map = {}
        knowledge_map = data.get("knowledge")
        if not isinstance(knowledge_map, dict):
            knowledge_map = {}
        _merge_topic_updates(topics_map, topics)
        _merge_knowledge_updates(knowledge_map, knowledge)
        _apply_bound_refresh(topics_map, bound_refresh)
        _apply_extensions_append(knowledge_map, extensions)
        _apply_active_marker(topics_map, knowledge_map, topics, knowledge)
        payload = {
            "v": 1,
            "store_root": str(Path(store.root).resolve()),
            "updated_at": _utc_now(),
            "topics": topics_map,
            "knowledge": knowledge_map,
        }
        _write_json_unique(wm_path, payload)
    finally:
        lock.release()


def _record_session_watermark(store, *, topics=None, knowledge=None,
                              bound_refresh=None, extensions=None) -> None:
    """fail-open 记录会话水位；无会话环境变量时零写入。"""
    keys = _session_recorder_keys()
    if not keys:
        return
    for client, session_id in keys:
        try:
            _record_for_key(
                store, client, session_id,
                topics=topics, knowledge=knowledge,
                bound_refresh=bound_refresh, extensions=extensions,
            )
        except BaseException:
            continue  # 记录器永远 fail-open


# ---------- 命令侧构造助手（单一出处） ----------


def _watermark_topic_update(topic_id, head_hop, base_sha, *, mode="read",
                            base_hop=None, base_sha_prefix="",
                            base_topic_id=None, base_head_hop=None,
                            known_bound_k=None, active=True) -> dict:
    return {
        "topic_id": str(topic_id),
        "head_hop": str(head_hop or ""),
        "base_sha": str(base_sha or ""),
        "mode": mode,
        "base_hop": base_hop,
        "base_sha_prefix": str(base_sha_prefix or ""),
        "base_topic_id": base_topic_id,
        "base_head_hop": base_head_hop,
        "known_bound_k": known_bound_k,
        "active": bool(active),
    }


def _watermark_knowledge_update(k_uid, k_slug, head_rev_oid, base_sha, *,
                                mode="read", base_rev_oid=None,
                                base_sha_prefix="", known_extensions=None,
                                active=True) -> dict:
    return {
        "k_uid": str(k_uid),
        "k_slug": str(k_slug or ""),
        "head_rev_oid": str(head_rev_oid or ""),
        "base_sha": str(base_sha or ""),
        "mode": mode,
        "base_rev_oid": base_rev_oid,
        "base_sha_prefix": str(base_sha_prefix or ""),
        "known_extensions": known_extensions,
        "active": bool(active),
    }


def _bound_k_map_from_probe(entries) -> dict:
    """probe_knowledge_refs 结果 → known_bound_k（存活目标取当前 head 签名）。"""
    mapping: dict = {}
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        uid = str(entry.get("k_uid") or "")
        if _WATERMARK_UID_RE.fullmatch(uid) is None:
            continue
        rev_oid = str(entry.get("head_rev_oid") or "")
        mapping[uid] = {"rev_oid": rev_oid}
    return mapping


def _current_bound_k_map(conn, topic_id) -> dict:
    """按 DB 当前绑定态构造 known_bound_k（仅用于 mount/save 全量快照）。"""
    mapping: dict = {}
    rows = conn.execute(
        "SELECT r.k_uid AS k_uid, d.head_rev_oid AS head_rev_oid"
        " FROM topic_knowledge_refs r"
        " LEFT JOIN knowledge_docs d ON d.k_uid=r.k_uid"
        " WHERE r.topic_id=? ORDER BY r.k_uid",
        (str(topic_id),),
    ).fetchall()
    for row in rows:
        uid = str(row["k_uid"])
        if _WATERMARK_UID_RE.fullmatch(uid) is None:
            continue
        mapping[uid] = {"rev_oid": str(row["head_rev_oid"] or "")}
    return mapping


def _incoming_extends_sources(conn, k_uid) -> list:
    """知识文档当前的入向 `extends` 来源集合（索引 idx_k_edges_dst）。"""
    rows = conn.execute(
        "SELECT src_k_uid FROM knowledge_edges"
        " WHERE dst_k_uid=? AND rel_type='extends' ORDER BY src_k_uid",
        (str(k_uid),),
    ).fetchall()
    sources: list = []
    for row in rows:
        uid = str(row["src_k_uid"])
        if uid != str(k_uid) and _WATERMARK_UID_RE.fullmatch(uid) is not None:
            if uid not in sources:
                sources.append(uid)
    return sources


def _binding_topic_ids(conn, k_uid) -> list:
    rows = conn.execute(
        "SELECT topic_id FROM topic_knowledge_refs WHERE k_uid=? ORDER BY topic_id",
        (str(k_uid),),
    ).fetchall()
    return [str(row["topic_id"]) for row in rows]


def _new_extends_edges_from_plan(plan, k_uid=None) -> list:
    """从写计划中派生**本次新写入**的 `extends` 边（绝不重查 DB 出边全集）。

    新边 = 新修订 relations 的 extends 目标集 − 旧修订的 extends 目标集；这样
    一条早已存在的 S->T 或本次无关保存都不会被误记进目标的 known_extensions。
    """
    edges: list = []
    for item in plan or []:
        if not isinstance(item, dict):
            continue
        uid = str(item.get("k_uid") or "")
        if _WATERMARK_UID_RE.fullmatch(uid) is None:
            continue
        if k_uid is not None and uid != str(k_uid):
            continue
        new_doc = item.get("new_doc")
        old_doc = item.get("old_doc")
        new_targets = {
            str(relation.get("target_uid", ""))
            for relation in getattr(new_doc, "relations", []) or []
            if str(relation.get("type", "")) == "extends"
        }
        old_targets = {
            str(relation.get("target_uid", ""))
            for relation in getattr(old_doc, "relations", []) or []
            if str(relation.get("type", "")) == "extends"
        } if old_doc is not None else set()
        for target in sorted(new_targets - old_targets):
            if _WATERMARK_UID_RE.fullmatch(target) is not None and target != uid:
                edges.append((uid, target))
    return edges


def _knowledge_md_sha(conn, k_uid) -> str:
    row = conn.execute(
        "SELECT md_sha256 FROM knowledge_docs WHERE k_uid=?", (str(k_uid),)
    ).fetchone()
    return str(row["md_sha256"]) if row is not None else ""


def _record_spec_from_save(conn, payload: dict, result: dict,
                           written_extensions=None) -> dict:
    """`td save`（含 --fork-as / 联合 knowledge_mutations）的记录规格。"""
    topic_id = str(result.get("topic_id") or "")
    base_hop = payload.get("base_hop") or None
    fork = bool(result.get("fork_base"))
    base_topic_id = str(payload.get("topic_id") or topic_id) if fork else topic_id
    base_head_hop = None
    if fork:
        source_row = conn.execute(
            "SELECT head_hop FROM topics WHERE topic_id=?", (base_topic_id,)
        ).fetchone()
        if source_row is not None:
            base_head_hop = str(source_row["head_hop"])
    topics = [
        _watermark_topic_update(
            topic_id,
            result.get("head_hop"),
            result.get("base_sha"),
            mode="create" if not base_hop else "modify",
            base_hop=base_hop,
            base_sha_prefix=payload.get("base_sha") or "",
            base_topic_id=base_topic_id,
            base_head_hop=base_head_hop,
            known_bound_k=_current_bound_k_map(conn, topic_id),
            active=True,
        )
    ]
    payload_entries = payload.get("knowledge_mutations") or []
    by_uid = {}
    by_slug = {}
    for entry in payload_entries:
        if isinstance(entry, dict):
            if entry.get("k_uid"):
                by_uid[str(entry["k_uid"])] = entry
            if entry.get("k_slug"):
                by_slug[str(entry["k_slug"])] = entry
    knowledge = []
    bound_refresh: dict = {}
    for written in result.get("knowledge") or []:
        if not isinstance(written, dict):
            continue
        k_uid = str(written.get("k_uid") or "")
        if _WATERMARK_UID_RE.fullmatch(k_uid) is None:
            continue
        source = by_uid.get(k_uid) or by_slug.get(str(written.get("k_slug") or "")) or {}
        base_rev_oid = source.get("base_rev_oid") or None
        md_sha = _knowledge_md_sha(conn, k_uid)
        knowledge.append(
            _watermark_knowledge_update(
                k_uid,
                written.get("k_slug"),
                written.get("rev_oid"),
                md_sha,
                mode="create" if not base_rev_oid else "modify",
                base_rev_oid=base_rev_oid,
                base_sha_prefix=source.get("base_sha") or "",
                active=False,
            )
        )
        bound_refresh[k_uid] = {
            "topics": _binding_topic_ids(conn, k_uid),
            "sig": {"rev_oid": str(written.get("rev_oid") or ""), "sha": md_sha},
        }
    return {
        "topics": topics,
        "knowledge": knowledge,
        "bound_refresh": bound_refresh,
        "extensions": list(written_extensions or []),
    }


def _record_spec_from_k_save(conn, payload: dict, result: dict,
                             written_extensions=None) -> dict:
    k_uid = str(result.get("k_uid") or "")
    if _WATERMARK_UID_RE.fullmatch(k_uid) is None:
        return {}
    base_rev_oid = payload.get("base_rev_oid") or None
    md_sha = _knowledge_md_sha(conn, k_uid)
    return {
        "knowledge": [
            _watermark_knowledge_update(
                k_uid,
                result.get("k_slug"),
                result.get("head_rev_oid"),
                md_sha,
                mode="create" if not base_rev_oid else "modify",
                base_rev_oid=base_rev_oid,
                base_sha_prefix=payload.get("base_sha") or "",
                active=True,
            )
        ],
        "bound_refresh": {
            k_uid: {
                "topics": _binding_topic_ids(conn, k_uid),
                "sig": {
                    "rev_oid": str(result.get("head_rev_oid") or ""),
                    "sha": md_sha,
                },
            }
        },
        "extensions": list(written_extensions or []),
    }


def _record_spec_from_k_merge(conn, result: dict, prior_row) -> dict:
    k_uid = str(result.get("dst_k_uid") or "")
    if _WATERMARK_UID_RE.fullmatch(k_uid) is None or prior_row is None:
        return {}
    md_sha = str(result.get("base_sha") or "")
    return {
        "knowledge": [
            _watermark_knowledge_update(
                k_uid,
                result.get("dst"),
                result.get("head_rev_oid"),
                md_sha,
                mode="modify",
                base_rev_oid=prior_row["head_rev_oid"],
                base_sha_prefix=prior_row["md_sha256"],
                active=True,
            )
        ],
        "bound_refresh": {
            k_uid: {
                "topics": _binding_topic_ids(conn, k_uid),
                "sig": {
                    "rev_oid": str(result.get("head_rev_oid") or ""),
                    "sha": md_sha,
                },
            }
        },
        # k merge 只保留 dst 既有 relations（可能删除边），从不新增 extends 边
        "extensions": [],
    }


def _record_spec_from_topic_merge(conn, result: dict, prior_row) -> dict:
    topic_id = str(result.get("topic_id") or "")
    if not topic_id or prior_row is None:
        return {}
    return {
        "topics": [
            _watermark_topic_update(
                topic_id,
                result.get("head_hop"),
                result.get("base_sha"),
                mode="modify",
                base_hop=prior_row["head_hop"],
                base_sha_prefix=prior_row["md_sha256"],
                base_topic_id=topic_id,
                known_bound_k=_current_bound_k_map(conn, topic_id),
                active=True,
            )
        ]
    }


# ---------- 白名单 GC 与 doctor 咨询项 ----------


def _gc_watermarks(state_dir=None, watermark_dir=None, now=None) -> dict:
    """白名单 GC：仅 `^[a-z0-9-]+-[0-9a-f]{16}\\.json$` 及其 `.lock`。

    阈值：>30 天 或 保有多于 200 个（按 mtime 保留最新 200）。绝不触碰
    `managed-hooks.json` / `recorder-metrics.json` 或其他文件名。
    """
    state_root = Path(state_dir) if state_dir is not None else resolve_state_dir()
    wm_root = Path(watermark_dir) if watermark_dir is not None else resolve_watermark_dir()
    now_ts = time.time() if now is None else float(now)
    removed = 0
    try:
        entries = list(wm_root.iterdir())
    except OSError:
        return {"removed": 0, "kept": 0}
    watermarks: list = []
    for path in entries:
        try:
            if not path.is_file():
                continue
        except OSError:
            continue
        name = path.name
        if name in (_MANAGED_HOOKS_FILE_NAME, _METRICS_FILE_NAME):
            continue
        if _WATERMARK_FILE_RE.fullmatch(name) is not None:
            try:
                watermarks.append((path.stat().st_mtime, path))
            except OSError:
                continue
        elif _WATERMARK_LOCK_RE.fullmatch(name) is not None:
            try:
                if now_ts - path.stat().st_mtime > _WATERMARK_MAX_AGE_SECONDS:
                    path.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                continue
    kept: list = []
    for mtime, path in watermarks:
        if now_ts - mtime > _WATERMARK_MAX_AGE_SECONDS:
            try:
                path.unlink(missing_ok=True)
                path.with_name(path.name + ".lock").unlink(missing_ok=True)
                removed += 1
            except OSError:
                pass
        else:
            kept.append((mtime, path))
    kept.sort(key=lambda item: (item[0], item[1].name))
    while len(kept) > _WATERMARK_MAX_FILES:
        _mtime, path = kept.pop(0)
        try:
            path.unlink(missing_ok=True)
            path.with_name(path.name + ".lock").unlink(missing_ok=True)
            removed += 1
        except OSError:
            pass
    return {"removed": removed, "kept": len(kept)}


def _sync_hook_doctor_report() -> dict:
    """咨询项：只读 `<state_dir>/managed-hooks.json` 与 `recorder-metrics.json`。"""
    state_root = resolve_state_dir()
    manifest_path = state_root / _MANAGED_HOOKS_FILE_NAME
    metrics_path = state_root / _METRICS_FILE_NAME
    report = {"name": "sync_hook", "status": "absent", "detail": "未发现安装清单"}
    skip_count = 0
    metrics = _load_json_object(metrics_path)
    try:
        skip_count = int(metrics.get("skip_count", 0) or 0)
    except (TypeError, ValueError):
        skip_count = 0
    report["skip_count"] = skip_count
    if not manifest_path.is_file():
        if skip_count:
            report["detail"] = f"未发现安装清单；recorder skip_count={skip_count}"
        return report
    data = _load_json_object(manifest_path)
    entries = data.get("hooks")
    if entries is None:
        entries = data.get("entries")
    if entries is None and isinstance(data, dict) and data.get("client"):
        entries = [data]
    if not isinstance(entries, list):
        report["status"] = "drift"
        report["detail"] = "managed-hooks.json 结构非法"
        return report
    if not entries:
        report["status"] = "absent"
        report["detail"] = "安装清单为空"
        return report
    drift: list = []
    stale: list = []
    for entry in entries:
        if not isinstance(entry, dict):
            drift.append("<non-object>")
            continue
        client = str(entry.get("client") or "?")
        hook_script = str(entry.get("hook_script_path") or "")
        config_path = str(entry.get("config_path") or "")
        if not hook_script or not Path(hook_script).is_file():
            drift.append(client)
            continue
        if config_path and not Path(config_path).exists():
            stale.append(client)
    if drift:
        report["status"] = "drift"
        report["detail"] = "钩子脚本缺失/清单不完整: " + ", ".join(sorted(drift))
    elif stale:
        report["status"] = "stale"
        report["detail"] = "客户端配置已不在: " + ", ".join(sorted(stale))
    else:
        report["status"] = "ok"
        report["detail"] = f"{len(entries)} 条安装记录"
    if skip_count:
        report["detail"] += f"；recorder skip_count={skip_count}"
    return report
