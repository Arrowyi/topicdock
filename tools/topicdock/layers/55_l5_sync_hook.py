# ===================== L5: Sync Hook (session watermark recorder & GC) =====================
"""引擎侧会话水位记录器与白名单 GC（design M3/C2）。

- 记录器在 `store.exclusive_lock()` 释放之后调用，只写用户状态缓存，不触 store。
- 每会话 `FileLock(<wm>.json.lock)` 有界阻塞（≤250ms，10ms 步长），超时 fail-open
  跳过并递增 `<state_dir>/recorder-metrics.json` 的 `skip_count`。
- 水位 JSON `"v": 1` 经 `atomic_write_text_unique` 写出；持锁内**最后记录者胜**。
- 写路径 base 相等规则：读/新建 `unverified: false`；修改写仅当本会话既有水位与
  写的 base 完全一致（hop_id/rev_oid 精确 + base_sha 走 `_cas_prefix` 前缀语义）
  才 `unverified: false`，否则 `unverified: true`。
- 遗留知识维兼容：水位中的遗留 `"knowledge"` 键（及 topic 条目里的 `known_bound_k`）
  只读忽略、原样保留（0 删除），不再写入任何知识维映射。
- `last_save_at`（可选，float Unix 秒）：仅写路径（mode create/modify：save、
  --fork-as、merge）盖时间戳；读路径（mode read：use）原样保留（缺失即缺失）。
- doctor 以 fail-open 调 `_gc_stop_guard()` 清理 `<state_dir>/stop-guard`
  （`${TOPICDOCK_STOP_GUARD_DIR:-<state_dir>/stop-guard}`）白名单文件。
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


def _mark_active(mapping: dict, active_key) -> None:
    for key, entry in mapping.items():
        if isinstance(entry, dict):
            entry["active"] = key == active_key


def _apply_active_marker(topics_map: dict, topics) -> None:
    """最后一次带 active 的 Topic 记录成为唯一 active 实体（其余降为 background）。"""
    active_key = None
    for update in topics or []:
        if isinstance(update, dict) and update.get("active"):
            active_key = str(update.get("topic_id") or "")
    if active_key is None:
        return
    _mark_active(topics_map, active_key)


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
        if mode in ("create", "modify"):
            # 写路径盖 `last_save_at`；读路径原样保留（缺失即缺失，不合成 0.0）
            entry["last_save_at"] = time.time()
        topics_map[topic_id] = entry


def _record_for_key(store, client: str, session_id: str, *, topics) -> None:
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
        has_legacy_knowledge = "knowledge" in data
        legacy_knowledge = data.get("knowledge")
        topics_map = data.get("topics")
        if not isinstance(topics_map, dict):
            topics_map = {}
        _merge_topic_updates(topics_map, topics)
        _apply_active_marker(topics_map, topics)
        payload = {
            "v": 1,
            "store_root": str(Path(store.root).resolve()),
            "updated_at": _utc_now(),
            "topics": topics_map,
        }
        if has_legacy_knowledge:
            # 遗留 `"knowledge"` 键：读忽略、原样保留（0 删除），绝不处理其内容
            payload["knowledge"] = legacy_knowledge
        _write_json_unique(wm_path, payload)
    finally:
        lock.release()


def _record_session_watermark(store, *, topics=None) -> None:
    """fail-open 记录会话水位；无会话环境变量时零写入。"""
    keys = _session_recorder_keys()
    if not keys:
        return
    for client, session_id in keys:
        try:
            _record_for_key(store, client, session_id, topics=topics)
        except BaseException:
            continue  # 记录器永远 fail-open


# ---------- 命令侧构造助手（单一出处） ----------


def _watermark_topic_update(topic_id, head_hop, base_sha, *, mode="read",
                            base_hop=None, base_sha_prefix="",
                            base_topic_id=None, base_head_hop=None,
                            active=True) -> dict:
    return {
        "topic_id": str(topic_id),
        "head_hop": str(head_hop or ""),
        "base_sha": str(base_sha or ""),
        "mode": mode,
        "base_hop": base_hop,
        "base_sha_prefix": str(base_sha_prefix or ""),
        "base_topic_id": base_topic_id,
        "base_head_hop": base_head_hop,
        "active": bool(active),
    }


def _record_spec_from_save(conn, payload: dict, result: dict) -> dict:
    """`topicdock save`（含 --fork-as）的记录规格。"""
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
    return {
        "topics": [
            _watermark_topic_update(
                topic_id,
                result.get("head_hop"),
                result.get("base_sha"),
                mode="create" if not base_hop else "modify",
                base_hop=base_hop,
                base_sha_prefix=payload.get("base_sha") or "",
                base_topic_id=base_topic_id,
                base_head_hop=base_head_hop,
                active=True,
            )
        ]
    }


def _record_spec_from_topic_merge(result: dict, prior_row) -> dict:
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
                active=True,
            )
        ]
    }


# ---------- 白名单 GC 与 doctor 咨询项 ----------


def _gc_whitelist_dir(root: Path, now_ts: float) -> dict:
    """白名单 GC 主体（水位与 stop-guard 共用）：仅
    `^[a-z0-9-]+-[0-9a-f]{16}\\.json$` 及其 `.lock`。

    阈值：>30 天 或 保有多于 200 个（按 mtime 保留最新 200）。绝不触碰
    `managed-hooks.json` / `recorder-metrics.json` 或其他文件名。
    """
    removed = 0
    try:
        entries = list(root.iterdir())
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


def _gc_watermarks(state_dir=None, watermark_dir=None, now=None) -> dict:
    """白名单 GC：仅 `^[a-z0-9-]+-[0-9a-f]{16}\\.json$` 及其 `.lock`。

    阈值：>30 天 或 保有多于 200 个（按 mtime 保留最新 200）。绝不触碰
    `managed-hooks.json` / `recorder-metrics.json` 或其他文件名。
    """
    state_root = Path(state_dir) if state_dir is not None else resolve_state_dir()
    wm_root = Path(watermark_dir) if watermark_dir is not None else resolve_watermark_dir()
    now_ts = time.time() if now is None else float(now)
    return _gc_whitelist_dir(wm_root, now_ts)


def _resolve_stop_guard_dir(state_dir=None) -> Path:
    """stop-guard 目录 `${TOPICDOCK_STOP_GUARD_DIR:-<state_dir>/stop-guard}`。"""
    override = os.environ.get("TOPICDOCK_STOP_GUARD_DIR") or ""
    if override:
        return Path(override).expanduser()
    root = Path(state_dir) if state_dir is not None else resolve_state_dir()
    return root / "stop-guard"


def _gc_stop_guard(state_dir=None, stop_guard_dir=None, now=None) -> dict:
    """stop-guard 目录白名单 GC（engine 腿）：语义与 `_gc_watermarks` 一致。"""
    state_root = Path(state_dir) if state_dir is not None else resolve_state_dir()
    guard_root = (
        Path(stop_guard_dir)
        if stop_guard_dir is not None
        else _resolve_stop_guard_dir(state_root)
    )
    now_ts = time.time() if now is None else float(now)
    return _gc_whitelist_dir(guard_root, now_ts)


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
