# ===================== ed L4.5: 崩溃安全、幂等可续跑的 purge 引擎（C3/F4） =====================
# 步骤顺序为绑定契约：
#   dry-run 确定性预计算 → 锁内校验 plan_token / 拒绝未决 pending undo →
#   (a) 任何删除之前写无正文意图日志 `.ed/undo/purge-pending.json`
#   (b) 先解码并截断触及受影响文件的 undo 条目（最新及更早；不建新 undo）
#   (c) 删除/重写目标 Markdown 现态与 History（已删则幂等跳过）
#   (d) SQLite secure_delete + 删目标行 + 重建 FTS + wal_checkpoint(TRUNCATE)
#   (e) 严格按意图清单清理 `.ed/{observations,stats}.json`
#   (f) 通知 2B 地图刷新 seam（lock_already_held 路径）
#   (g) 删除意图日志。
# `purge --resume` / `doctor --resume-purge` 仅按意图日志幂等续跑 (b)–(g) 至清净。

ED_PURGE_SCHEMA_VERSION = 1

# 可观测/测试注入 seam：记录 purge 步骤事件（默认 no-op）。
ED_PURGE_TRACE_HOOK = None
# 崩溃模拟故障注入 seam：环境变量命中当前步骤事件名 → 该步边界硬崩溃（os._exit，
# 跳过 finally/atexit，模拟断电），用于验证 `purge --resume` / `doctor --resume-purge`。
ED_PURGE_FAULT_ENV = "EXPERIENCEDOCK_PURGE_FAULT"
ED_PURGE_FAULT_EXIT_CODE = 137


class EdPurgeWalBlockedError(EdError):
    """WAL checkpoint(TRUNCATE) 被阻塞或失败：purge 中止并保留意图日志待 resume。"""


def ed_purge_trace(event: str, info=None) -> None:
    hook = ED_PURGE_TRACE_HOOK
    if hook is not None:
        hook(event, info)
    if os.environ.get(ED_PURGE_FAULT_ENV) == event:
        os._exit(ED_PURGE_FAULT_EXIT_CODE)


def ed_purge_pending_exists(store: EdStore) -> bool:
    return ed_purge_pending_path(store).is_file()


# ---- dry-run：确定性预算清单与内容绑定 plan_token ----


def _ed_purge_parse_target(store: EdStore, target, key, observation) -> dict:
    if observation is not None:
        if target is not None or key is not None:
            raise EdInvalidInputError("--observation 与 target/key 互斥")
        if not isinstance(observation, str) or not observation.strip():
            raise EdInvalidInputError("observation 必须是非空字符串")
        return {"kind": "", "doc_id": "", "key": None, "observation": observation}
    if not isinstance(target, str) or not target.strip():
        raise EdInvalidInputError("必须提供 target 或 --observation")
    if key is not None and (not isinstance(key, str) or not KEY_RE.fullmatch(key)):
        raise EdInvalidInputError(f"key 违反语法 {KEY_RE.pattern}: {key!r}")
    text = target.strip()
    if ":" in text:
        kind, _, doc_id = text.partition(":")
        if kind not in ("entity", "lesson"):
            raise EdInvalidInputError(f"未知 purge target kind: {kind!r}")
        doc_id = validate_doc_id(doc_id)
    else:
        doc_id = validate_doc_id(text)
        if entity_doc_path(store, doc_id).is_file():
            kind = "entity"
        elif lesson_doc_path(store, doc_id).is_file():
            kind = "lesson"
        else:
            raise EdNotFoundError(f"purge 目标不存在: {text}")
    if kind == "entity":
        if not entity_doc_path(store, doc_id).is_file():
            raise EdNotFoundError(f"entity 文档不存在: {doc_id}")
    else:
        if key is not None:
            raise EdInvalidInputError("key 级 purge 仅支持 entity")
        if not lesson_doc_path(store, doc_id).is_file():
            raise EdNotFoundError(f"lesson 文档不存在: {doc_id}")
    return {"kind": kind, "doc_id": doc_id, "key": key, "observation": None}


def _ed_plan_token(core: dict) -> str:
    payload = json.dumps(
        core, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _ed_plan_core(plan: dict) -> dict:
    if not isinstance(plan, dict):
        raise EdInvalidInputError("purge plan 必须是 JSON 对象")
    for key in (
        "target",
        "scrub_observation_keys",
        "scrub_stat_lesson_ids",
        "affected_relpaths",
        "base_shas",
    ):
        if key not in plan:
            raise EdInvalidInputError(f"purge plan 缺少字段: {key}")
    return {
        "schema_version": plan.get("schema_version", ED_PURGE_SCHEMA_VERSION),
        "target": plan.get("target"),
        "scrub_observation_keys": plan.get("scrub_observation_keys"),
        "scrub_stat_lesson_ids": plan.get("scrub_stat_lesson_ids"),
        "affected_relpaths": plan.get("affected_relpaths"),
        "base_shas": plan.get("base_shas"),
    }


def ed_purge_dry_run(
    store: EdStore,
    target=None,
    *,
    key=None,
    observation=None,
    today=None,
) -> dict:
    """确定性预计算 purge 计划（只读，0 写盘）：返回清单与绑定内容的 plan_token。"""
    require_initialized(store)
    spec = _ed_purge_parse_target(store, target, key, observation)
    markdown_relpath = None
    scrubbed_terms = set()
    stat_terms = set()
    if spec["observation"] is None:
        kind = spec["kind"]
        doc_id = spec["doc_id"]
        if kind == "entity":
            doc = read_entity_doc(store, doc_id)
            markdown_relpath = f"entities/{doc_id}.md"
            all_keys = {entry.key for entry in doc.active} | {
                record.key for record in doc.history
            }
            if spec["key"] is not None:
                target_key = spec["key"]
                if target_key not in all_keys:
                    raise EdNotFoundError(
                        f"entity {doc_id} 不存在条目 key={target_key}"
                    )
                # 键级抹除仅 target_key 本身被抹；标题/别名保留在文档中
                scrubbed_terms = {target_key}
                # 键级 stats 仅以 target_key 为抹除项（doc_id/标题/别名对应统计保留）
                stat_terms = {target_key}
            else:
                scrubbed_terms = set(all_keys) | {doc.title, *doc.aliases}
                stat_terms = set(all_keys) | {doc_id, doc.title, *doc.aliases}
        else:
            doc = read_lesson_doc(store, doc_id)
            markdown_relpath = f"lessons/{doc_id}.md"
            scrubbed_terms = {doc_id, doc.title, *doc.aliases}
            stat_terms = {doc_id, doc.title, *doc.aliases}

    terms_lower = {str(term).lower() for term in scrubbed_terms if isinstance(term, str) and term}
    observations = load_observations(store)
    selected_obs_keys = set()
    for obs in observations:
        tkey = obs["topic_key"]
        label = obs["label"]
        match = False
        if spec["observation"] is not None:
            match = tkey == spec["observation"]
        else:
            tid = spec["doc_id"]
            target_key = spec["key"]
            if obs.get("entity_id") == tid:
                if target_key is None:
                    match = True
                elif obs.get("key") == target_key:
                    match = True
            if not match:
                if target_key is not None:
                    match = tkey == tid or tkey == f"{tid}:{target_key}"
                else:
                    match = tkey == tid or tkey.startswith(tid + ":")
            if not match and terms_lower:
                match = (
                    tkey.lower() in terms_lower or label.lower() in terms_lower
                )
        if match:
            selected_obs_keys.add(tkey)

    stat_lower = {str(term).lower() for term in stat_terms if isinstance(term, str) and term}
    stats = load_stats(store)
    scrub_stat_lesson_ids = sorted(
        stat_key for stat_key in stats if stat_key.lower() in stat_lower
    )

    affected = []
    if markdown_relpath is not None:
        affected.append(markdown_relpath)
    if selected_obs_keys or spec["observation"] is not None:
        affected.append(".ed/observations.json")
    if scrub_stat_lesson_ids:
        affected.append(".ed/stats.json")
    affected_relpaths = sorted(set(affected))
    base_shas = {}
    for relpath in affected_relpaths:
        path = store.root / relpath
        base_shas[relpath] = file_sha256(path) if path.is_file() else None

    core = {
        "schema_version": ED_PURGE_SCHEMA_VERSION,
        "target": spec,
        "scrub_observation_keys": sorted(selected_obs_keys),
        "scrub_stat_lesson_ids": scrub_stat_lesson_ids,
        "affected_relpaths": affected_relpaths,
        "base_shas": base_shas,
    }
    payload = dict(core)
    payload["status"] = "OK"
    payload["purged"] = False
    payload["plan_token"] = _ed_plan_token(core)
    return payload


# ---- 执行步骤 (b)–(g) ----


def _ed_purge_rewrite_markdown(store: EdStore, target: dict) -> None:
    if not isinstance(target, dict):
        raise EdInvalidInputError("purge 意图 target 非法")
    if target.get("observation") is not None:
        return
    kind = target.get("kind")
    doc_id = target.get("doc_id")
    key = target.get("key")
    if kind not in ("entity", "lesson") or not isinstance(doc_id, str) or not doc_id:
        raise EdInvalidInputError("purge 意图 target 非法")
    if kind == "entity":
        path = store.entities_dir / f"{doc_id}.md"
        if key is None:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            return
        if not path.is_file():
            return  # 幂等跳过
        doc = read_entity_doc(store, doc_id)
        new_active = [entry for entry in doc.active if entry.key != key]
        new_history = [record for record in doc.history if record.key != key]
        if len(new_active) == len(doc.active) and len(new_history) == len(doc.history):
            return  # 幂等跳过
        new_doc = replace(doc, active=new_active, history=new_history)
        atomic_write_text_unique(path, render_entity_text(new_doc))
        return
    path = store.lessons_dir / f"{doc_id}.md"
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _ed_purge_scrub_db(store: EdStore, intent: dict) -> None:
    db_path = store.db_path
    if not db_path.is_file() or db_path.stat().st_size == 0:
        return
    ed_existing_schema_status(db_path)
    target = intent.get("target") or {}
    observation = target.get("observation")
    kind = target.get("kind")
    doc_id = target.get("doc_id")
    key = target.get("key")
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA secure_delete = ON")
        conn.execute("BEGIN IMMEDIATE")
        if observation is None and kind in ("entity", "lesson") and doc_id:
            if kind == "entity" and key is not None:
                conn.execute(
                    "DELETE FROM triggers WHERE kind = ? AND doc_id = ? AND key = ?",
                    (kind, doc_id, key),
                )
            else:
                conn.execute(
                    "DELETE FROM docs WHERE kind = ? AND doc_id = ?", (kind, doc_id)
                )
                conn.execute(
                    "DELETE FROM triggers WHERE kind = ? AND doc_id = ?",
                    (kind, doc_id),
                )
                conn.execute(
                    "DELETE FROM ed_fts WHERE kind = ? AND ref = ?", (kind, doc_id)
                )
        # 重建 FTS：清空后按剩余 docs 行从磁盘重新索引（彻底抹去被删条目词元）
        conn.execute("DELETE FROM ed_fts")
        remaining = conn.execute("SELECT kind, doc_id FROM docs").fetchall()
        for row in remaining:
            rkind = row["kind"]
            rdoc_id = row["doc_id"]
            directory = store.entities_dir if rkind == "entity" else store.lessons_dir
            path = directory / f"{rdoc_id}.md"
            if not path.is_file():
                continue
            try:
                raw = path.read_bytes()
                doc = _ed_parse_doc_text(rkind, rdoc_id, raw.decode("utf-8"))
            except (EdError, UnicodeDecodeError, OSError):
                continue
            fts_text = (
                _ed_entity_fts_text(doc)
                if rkind == "entity"
                else _ed_lesson_fts_text(doc)
            )
            conn.execute(
                "INSERT INTO ed_fts (kind, ref, text) VALUES (?, ?, ?)",
                (rkind, rdoc_id, fts_text),
            )
        conn.execute("COMMIT")
        # VACUUM 在 secure_delete 基础上重写主库文件，消除页内 slack / 历史空闲页残留
        try:
            conn.execute("VACUUM")
        except sqlite3.Error as exc:
            raise EdPurgeWalBlockedError(
                f"WAL 模式 VACUUM 失败，purge 中止并保留意图日志: {exc}"
            ) from exc
        try:
            checkpoint_row = conn.execute(
                "PRAGMA wal_checkpoint(TRUNCATE)"
            ).fetchone()
        except sqlite3.Error as exc:
            raise EdPurgeWalBlockedError(
                f"WAL checkpoint(TRUNCATE) 执行失败，purge 中止并保留意图日志: {exc}"
            ) from exc
        if checkpoint_row is None or int(checkpoint_row[0]) != 0:
            raise EdPurgeWalBlockedError(
                "WAL checkpoint(TRUNCATE) 被外部读者/写者阻塞"
                f"（结果 {tuple(checkpoint_row) if checkpoint_row is not None else None}）；"
                "purge 中止并保留 purge-pending.json 待 resume"
            )
    finally:
        conn.close()


def _ed_purge_scrub_sidecars(store: EdStore, intent: dict) -> None:
    scrub_obs = set(intent.get("scrub_observation_keys") or [])
    if scrub_obs:
        observations = load_observations(store)
        kept = [item for item in observations if item["topic_key"] not in scrub_obs]
        if len(kept) != len(observations):
            save_observations(store, kept)
    scrub_stats = set(intent.get("scrub_stat_lesson_ids") or [])
    if scrub_stats:
        stats = load_stats(store)
        kept_stats = {
            key: value for key, value in stats.items() if key not in scrub_stats
        }
        if len(kept_stats) != len(stats):
            save_stats(store, kept_stats)


def _ed_purge_steps_locked(
    store: EdStore, intent: dict, *, no_map_sync: bool = False
) -> None:
    affected = list(intent.get("affected_relpaths") or [])
    # (b) 先解码并截断触及受影响文件的 undo 条目（最新及更早；绝不建新 undo）
    ed_undo_truncate_affected(store, affected)
    ed_purge_trace("undo_truncated", {"affected": affected})
    # (c) 删除/重写目标 Markdown（幂等）
    _ed_purge_rewrite_markdown(store, intent.get("target") or {})
    ed_purge_trace("markdown_updated", {})
    # (d) SQLite secure_delete + 删行 + 重建 FTS + WAL 截断
    _ed_purge_scrub_db(store, intent)
    ed_purge_trace("db_scrubbed", {})
    # (e) 严格按意图清单清理侧车
    _ed_purge_scrub_sidecars(store, intent)
    ed_purge_trace("sidecars_scrubbed", {})
    # (f) 锁内同步/地图刷新 seam（lock_already_held，绝不二次加锁）
    ed_prepare_read(
        store,
        lock_already_held=True,
        map_reason="purge",
        force_map_refresh=True,
        no_map_sync=no_map_sync,
    )
    # (g) 删除意图日志
    intent_path = ed_purge_pending_path(store)
    try:
        intent_path.unlink()
    except FileNotFoundError:
        pass
    ed_purge_trace("purge_complete", {})


def ed_purge_execute(
    store: EdStore,
    plan,
    plan_token,
    *,
    lock_already_held: bool = False,
    no_map_sync: bool = False,
) -> dict:
    """执行 purge：锁内先拒未决操作（INTERRUPTED_OP）→ 校验内容绑定 plan_token →
    锁内补算复核 → (a)–(g)。"""
    require_initialized(store)

    def _run_locked() -> dict:
        ed_guard_rollback_pending(store)
        if ed_undo_pending_entries(store) or ed_purge_pending_exists(store):
            raise EdGuardError(
                ED_GUARD_INTERRUPTED_OP,
                "存在未解决 pending undo 或 purge-pending.json，拒绝新的 purge",
            )
        if not isinstance(plan_token, str) or not plan_token.strip():
            raise EdInvalidInputError("缺少 purge plan_token")
        core = _ed_plan_core(plan)
        if _ed_plan_token(core) != plan_token:
            raise EdStaleBaseError("STALE_BASE: purge plan_token 与计划内容不符")
        spec = plan.get("target")
        if not isinstance(spec, dict):
            raise EdInvalidInputError("purge plan.target 非法")
        observation = spec.get("observation")
        key = spec.get("key")
        if observation is not None:
            target_arg = None
        else:
            if spec.get("kind") not in ("entity", "lesson") or not isinstance(
                spec.get("doc_id"), str
            ):
                raise EdInvalidInputError("purge plan.target 非法")
            target_arg = f"{spec['kind']}:{spec['doc_id']}"
        current = ed_purge_dry_run(
            store, target_arg, key=key, observation=observation
        )
        if current["plan_token"] != plan_token:
            raise EdStaleBaseError("STALE_BASE: purge 计划内容已变化，请重新 dry-run")
        purge_id = f"{int(time.time() * 1000)}-{os.urandom(4).hex()}"
        intent = {
            "schema_version": ED_PURGE_SCHEMA_VERSION,
            "purge_id": purge_id,
            "target": current["target"],
            "affected_relpaths": current["affected_relpaths"],
            "scrub_observation_keys": current["scrub_observation_keys"],
            "scrub_stat_lesson_ids": current["scrub_stat_lesson_ids"],
        }
        intent_path = ed_purge_pending_path(store)
        intent_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text_unique(
            intent_path,
            json.dumps(intent, ensure_ascii=False, sort_keys=True) + "\n",
        )
        ed_purge_trace("intent_written", {"purge_id": purge_id})
        _ed_purge_steps_locked(store, intent, no_map_sync=no_map_sync)
        return {
            "schema_version": ED_PURGE_SCHEMA_VERSION,
            "status": "OK",
            "purged": True,
            "purge_id": purge_id,
            "target": intent["target"],
            "scrub_observation_keys": intent["scrub_observation_keys"],
            "scrub_stat_lesson_ids": intent["scrub_stat_lesson_ids"],
            "affected_relpaths": intent["affected_relpaths"],
        }

    if lock_already_held:
        return _run_locked()
    with FileLock(ed_lock_path(store)):
        return _run_locked()


def ed_purge_resume(
    store: EdStore, *, lock_already_held: bool = False, no_map_sync: bool = False
) -> dict:
    """按 `.ed/undo/purge-pending.json` 幂等续跑 (b)–(g)；无意图日志则干净空操作。"""
    require_initialized(store)

    def _run_locked() -> dict:
        ed_guard_rollback_pending(store)
        intent_path = ed_purge_pending_path(store)
        if not intent_path.is_file():
            return {
                "schema_version": ED_PURGE_SCHEMA_VERSION,
                "status": "OK",
                "resumed": False,
                "clean": True,
            }
        try:
            raw = intent_path.read_text(encoding="utf-8")
            intent = json.loads(raw)
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            raise EdInvalidInputError(f"purge 意图日志损坏: {exc}") from exc
        if not isinstance(intent, dict):
            raise EdInvalidInputError("purge 意图日志顶层必须是 JSON 对象")
        for field_name in (
            "purge_id",
            "target",
            "affected_relpaths",
            "scrub_observation_keys",
            "scrub_stat_lesson_ids",
        ):
            if field_name not in intent:
                raise EdInvalidInputError(f"purge 意图日志缺少字段: {field_name}")
        _ed_purge_steps_locked(store, intent, no_map_sync=no_map_sync)
        return {
            "schema_version": ED_PURGE_SCHEMA_VERSION,
            "status": "OK",
            "resumed": True,
            "clean": True,
            "purge_id": intent.get("purge_id", ""),
            "target": intent.get("target"),
        }

    if lock_already_held:
        return _run_locked()
    with FileLock(ed_lock_path(store)):
        return _run_locked()
