# ===================== L4: SelfHeal & Undo =====================

"""L4 自愈引擎（design §2.3，D-P20/21/23/33/35）：七步自愈序 ⑦→⑥→③→①→②→⑤→④。

调用方须持排他锁（D-P2）。本层自行管理 DB 事务并在成功路径统一提交；
崩溃中断后下次自愈按幂等语义收敛。冷重建写 `topicdock.db.tmp` 后 `os.replace`
原子替换并删旧 `-wal/-shm`（D-P12）。
"""

# ---------- 共享重放内核（反向路径，D-P22） ----------

_HOP_FILE_RE = re.compile(r"^hop-(\d+)\.md$")
_TOPIC_FILE_RE = re.compile(r"^([a-z0-9][a-z0-9-]{0,63})\.md$")

_AMEND_PENDING_NAME = ".topicdock-amend-pending.json"
_PUBLISHED_LEDGER_NAME = ".topicdock-published.json"

# 版本守卫短读上限：远超任何合法 frontmatter，防上限误伤真实高版本文件。
_SCHEMA_HEADER_SCAN_LIMIT = 64 * 1024
_SCHEMA_SCAN_CHUNK = 8192
_UNIVERSAL_LINE_RE = re.compile(rb"\r\n|\r|\n")


# ---------- 独立本地封板台账（design §2.3，D8） ----------

def read_published_oids(store: StoreContext) -> tuple[set[str], bool]:
    """读封板台账：返回 (已封板 oid 集, is_corrupt)。

    - 文件缺失 → `(set(), False)`（无封板记录，不触发失败关闭）；
    - 其它读取失败（目录占位、权限不足等）/ JSON 语法损坏 / `v != 1` /
      `published_oids` 非字符串列表 → `(set(), True)`，调用方须按失败关闭处理
      （拒绝原地 amend 与一切 undo）。
    """
    path = store.root / _PUBLISHED_LEDGER_NAME
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return set(), False
    except (OSError, ValueError):
        return set(), True
    try:
        data = json.loads(text)
    except ValueError:
        return set(), True
    if not isinstance(data, dict):
        return set(), True
    version = data.get("v")
    if isinstance(version, bool) or not isinstance(version, int) or version != 1:
        return set(), True
    raw = data.get("published_oids")
    if not isinstance(raw, list) or any(not isinstance(oid, str) for oid in raw):
        return set(), True
    return set(raw), False


def read_tombstones_ledger(store: StoreContext) -> tuple[dict[str, dict], bool]:
    """读墓碑台账：返回 (uid -> 墓碑对象, is_corrupt)。

    - 文件不存在 → `({}, False)`；
    - 读取失败 / JSON 语法损坏 / 顶层非对象 / `v != 1` → `({}, True)`。
    """
    path = store.tombstones_path
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}, False
    except (OSError, ValueError):
        return {}, True
    try:
        data = json.loads(text)
    except ValueError:
        return {}, True
    if not isinstance(data, dict):
        return {}, True
    version = data.get("v")
    if isinstance(version, bool) or not isinstance(version, int) or version != 1:
        return {}, True
    raw = data.get("tombstones", {})
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        return {}, True
    out: dict[str, dict] = {}
    for uid, entry in raw.items():
        if not isinstance(entry, dict):
            return {}, True
        out[str(uid)] = entry
    return out, False


def mark_published_oids(store: StoreContext, oids) -> None:
    """把 `oids` 并入封板台账并原子落盘 `{"v": 1, "published_oids": sorted([...])}`。

    锁约定：调用方必须已持 `store.exclusive_lock()`；本函数内部不再加锁。
    无 CLI 暴露（供未来 export/sync 与测试直调）。

    失败关闭：台账已损坏（`is_corrupt == True`）时**拒绝覆写**并抛 `InvalidInput`，
    原台账字节保持不变——绝不静默遗忘既有封板记录。
    """
    existing, is_corrupt = read_published_oids(store)
    if is_corrupt:
        raise InvalidInput(
            "封板台账损坏（失败关闭）：拒绝覆写，请先人工修复或删除该台账"
        )
    merged = set(existing)
    merged.update(str(oid) for oid in oids)
    atomic_write_text(
        store.root / _PUBLISHED_LEDGER_NAME,
        json.dumps(
            {"v": 1, "published_oids": sorted(merged)},
            ensure_ascii=False,
            sort_keys=True,
        )
        + "\n",
    )


# ---------- D6：墓碑台账单源与 v:2 pending 日志统一恢复（design §3.5.7） ----------

_TOMBSTONE_LEDGER_VERSION = 1
_TOMBSTONE_PENDING_NAME = ".topicdock-tombstone-pending.json"
_TOMBSTONE_PENDING_VERSION = 2
_TOMBSTONE_PENDING_OPS = ("k_delete", "delete", "k_merge", "import_propagate")
_TOMBSTONE_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_TOMBSTONE_LEDGER_ENTRY_KEYS = frozenset(
    {
        "kind",
        "slug",
        "deleted_at",
        "max_rev_seq",
        "last_rev_oid",
        "covered_oids",
        "absorbed_uids",
        "merged_into_uid",
    }
)


class _PendingSchemaError(Exception):
    """pending 日志 v:2 schema 校验失败（内部信号：读侧转卡住态、写侧 exit 7）。"""


class _PendingStuck(Exception):
    """pending 日志收敛前置不满足（保留日志进入卡住态）。"""


def serialize_tombstones_ledger(ledger: dict) -> str:
    """墓碑台账唯一序列化源（`target_ledger_sha` 逐字节一致）。"""
    return (
        json.dumps(
            {"v": _TOMBSTONE_LEDGER_VERSION, "tombstones": ledger},
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
        )
        + "\n"
    )


def read_tombstone_ledger_strict(store: StoreContext) -> dict[str, dict]:
    """失败关闭读取墓碑台账：损坏 → InvalidInput（exit 7），绝不静默丢弃。"""
    ledger, is_corrupt = read_tombstones_ledger(store)
    if is_corrupt:
        raise InvalidInput(
            "墓碑台账损坏（失败关闭）：请修复或删除 tombstones/index.json"
        )
    return ledger


def write_tombstone_ledger(store: StoreContext, ledger: dict) -> None:
    """原子写墓碑台账（`tombstones/index.json`，v: 1）。"""
    store.tombstones_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(store.tombstones_path, serialize_tombstones_ledger(ledger))


def _tombstone_row_tuple(uid: str, entry: dict) -> tuple:
    """唯一规范化行投影（covered/absorbed 排序去重），三处共用同一比较口径。"""
    try:
        max_rev_seq = int(entry.get("max_rev_seq", 0) or 0)
    except (TypeError, ValueError):
        max_rev_seq = 0
    return (
        str(uid),
        str(entry.get("kind", "")),
        str(entry.get("slug", "")),
        str(entry.get("deleted_at", "")),
        max_rev_seq,
        str(entry.get("last_rev_oid", "")),
        tuple(sorted({str(oid) for oid in (entry.get("covered_oids") or [])})),
        tuple(sorted({str(item) for item in (entry.get("absorbed_uids") or [])})),
        str(entry.get("merged_into_uid", "") or ""),
    )


def upsert_tombstone_row(conn: sqlite3.Connection, uid: str, entry: dict) -> None:
    """按规范化投影 upsert `knowledge_tombstones` 行。"""
    row = _tombstone_row_tuple(uid, entry)
    conn.execute(
        "INSERT OR REPLACE INTO knowledge_tombstones(uid, kind, slug, deleted_at,"
        " max_rev_seq, last_rev_oid, covered_oids_json, absorbed_uids_json,"
        " merged_into_uid) VALUES(?,?,?,?,?,?,?,?,?)",
        (
            row[0],
            row[1],
            row[2],
            row[3],
            row[4],
            row[5],
            json.dumps(list(row[6]), ensure_ascii=False),
            json.dumps(list(row[7]), ensure_ascii=False),
            row[8],
        ),
    )


def _tombstone_merge_rank(entry: dict) -> tuple:
    """墓碑胜负全序（含全部参与输出的可变标量），保证 A↔B 双向逐字段相等。"""
    try:
        seq = int(entry.get("max_rev_seq", 0) or 0)
    except (TypeError, ValueError):
        seq = 0
    return (
        seq,
        str(entry.get("deleted_at", "") or ""),
        str(entry.get("last_rev_oid", "") or ""),
        str(entry.get("merged_into_uid", "") or ""),
        str(entry.get("slug", "") or ""),
        str(entry.get("kind", "") or ""),
    )


def _merge_tombstone_entry(existing, new: dict) -> dict:
    """同 uid 墓碑合并：max_rev_seq 取大、covered/absorbed 并集、新者胜标量（可交换）。"""
    if not isinstance(existing, dict):
        return dict(new)
    try:
        old_seq = int(existing.get("max_rev_seq", 0) or 0)
    except (TypeError, ValueError):
        old_seq = 0
    try:
        new_seq = int(new.get("max_rev_seq", 0) or 0)
    except (TypeError, ValueError):
        new_seq = 0
    newer, older = (
        (new, existing)
        if _tombstone_merge_rank(new) >= _tombstone_merge_rank(existing)
        else (existing, new)
    )
    return {
        "kind": str(newer.get("kind") or older.get("kind") or ""),
        "slug": str(newer.get("slug") or older.get("slug") or ""),
        "deleted_at": str(newer.get("deleted_at") or older.get("deleted_at") or ""),
        "max_rev_seq": max(old_seq, new_seq),
        "last_rev_oid": str(
            newer.get("last_rev_oid") or older.get("last_rev_oid") or ""
        ),
        "covered_oids": sorted(
            {str(oid) for oid in (existing.get("covered_oids") or [])}
            | {str(oid) for oid in (new.get("covered_oids") or [])}
        ),
        "absorbed_uids": sorted(
            {str(uid) for uid in (existing.get("absorbed_uids") or [])}
            | {str(uid) for uid in (new.get("absorbed_uids") or [])}
        ),
        "merged_into_uid": str(
            newer.get("merged_into_uid") or older.get("merged_into_uid") or ""
        ),
    }


def _tombstone_blocks_topic(ledger: dict, head_oid) -> bool:
    """主题 head hop_oid 命中任一墓碑 `covered_oids` → Delete-Wins 抑制。"""
    if not head_oid:
        return False
    for entry in ledger.values():
        covered = entry.get("covered_oids")
        if isinstance(covered, list) and str(head_oid) in {
            str(oid) for oid in covered
        }:
            return True
    return False


def _sync_knowledge_tombstones_table(conn: sqlite3.Connection, ledger: dict) -> int:
    """以 `tombstones/index.json` 为真相源对齐轻量墓碑表；一致时 0 写入。"""
    existing: dict[str, tuple] = {}
    for row in conn.execute("SELECT * FROM knowledge_tombstones"):
        existing[str(row["uid"])] = _tombstone_row_tuple(
            str(row["uid"]),
            {
                "kind": row["kind"],
                "slug": row["slug"],
                "deleted_at": row["deleted_at"],
                "max_rev_seq": row["max_rev_seq"],
                "last_rev_oid": row["last_rev_oid"],
                "covered_oids": _json_list(row["covered_oids_json"]),
                "absorbed_uids": _json_list(row["absorbed_uids_json"]),
                "merged_into_uid": row["merged_into_uid"],
            },
        )
    desired = {
        str(uid): _tombstone_row_tuple(str(uid), entry)
        for uid, entry in ledger.items()
    }
    if existing == desired:
        return 0
    changed = 0
    for uid, tuple_value in desired.items():
        if existing.get(uid) != tuple_value:
            upsert_tombstone_row(conn, uid, ledger[uid])
            changed += 1
    for uid in existing:
        if uid not in desired:
            conn.execute("DELETE FROM knowledge_tombstones WHERE uid=?", (uid,))
            changed += 1
    return changed


# ---------- v:2 pending 日志 schema 与读写 ----------

def _pending_rel_path(store: StoreContext, path) -> str:
    """把库内绝对路径写成相对 `store.root` 的 POSIX 字符串。"""
    root = store.root.resolve()
    resolved = Path(path).resolve()
    try:
        return resolved.relative_to(root).as_posix()
    except ValueError:
        raise InvalidInput(f"pending 路径越界（不在库内）: {path}")


def _pending_join(store: StoreContext, rel: str) -> Path:
    return store.root.joinpath(*str(rel).split("/"))


def _validate_pending_sha(value, field: str, *, allow_missing: bool = False) -> str:
    if allow_missing and value == "MISSING":
        return "MISSING"
    if not isinstance(value, str) or _TOMBSTONE_SHA_RE.fullmatch(value) is None:
        raise _PendingSchemaError(f"{field} 非 64 位小写 hex: {value!r}")
    return value


def _validate_pending_rel_path(store: StoreContext, value, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise _PendingSchemaError(f"{field} 缺失/非字符串")
    if "\\" in value or value.startswith("/"):
        raise _PendingSchemaError(f"{field} 非库内相对 POSIX 路径: {value!r}")
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise _PendingSchemaError(f"{field} 含越界/空路径段: {value!r}")
    root = store.root.resolve()
    target = store.root.joinpath(*parts).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        raise _PendingSchemaError(f"{field} 越界: {value!r}")
    return value


def _validate_pending_ledger(
    store: StoreContext, ledger, field: str, *, allow_empty: bool
) -> dict:
    if not isinstance(ledger, dict):
        raise _PendingSchemaError(f"{field} 非对象")
    if not ledger and not allow_empty:
        raise _PendingSchemaError(f"{field} 不得为空")
    for uid, entry in ledger.items():
        if not isinstance(uid, str) or not uid:
            raise _PendingSchemaError(f"{field} uid 非法: {uid!r}")
        if not isinstance(entry, dict):
            raise _PendingSchemaError(f"{field}[{uid}] 非对象")
        if set(entry) != _TOMBSTONE_LEDGER_ENTRY_KEYS:
            raise _PendingSchemaError(f"{field}[{uid}] 键集非法")
        if entry.get("kind") not in ("knowledge", "topic"):
            raise _PendingSchemaError(f"{field}[{uid}].kind 非法")
        for name in ("slug", "deleted_at", "last_rev_oid", "merged_into_uid"):
            if not isinstance(entry.get(name), str):
                raise _PendingSchemaError(f"{field}[{uid}].{name} 非字符串")
        if type(entry.get("max_rev_seq")) is not int or entry["max_rev_seq"] < 0:
            raise _PendingSchemaError(f"{field}[{uid}].max_rev_seq 非自然数")
        for name in ("covered_oids", "absorbed_uids"):
            items = entry.get(name)
            if not isinstance(items, list) or any(
                not isinstance(item, str) for item in items
            ):
                raise _PendingSchemaError(f"{field}[{uid}].{name} 非字符串列表")
    return ledger


def _validate_pending_deferred(store: StoreContext, value) -> list:
    if not isinstance(value, list):
        raise _PendingSchemaError("deferred 非列表")
    out: list = []
    for index, item in enumerate(value):
        if not isinstance(item, dict) or set(item) != {"path", "expected_sha"}:
            raise _PendingSchemaError(f"deferred[{index}] 键集非法")
        out.append(
            {
                "path": _validate_pending_rel_path(
                    store, item.get("path"), f"deferred[{index}].path"
                ),
                "expected_sha": _validate_pending_sha(
                    item.get("expected_sha"), f"deferred[{index}].expected_sha"
                ),
            }
        )
    return out


def _validate_pending_plan(store: StoreContext, value) -> list:
    if not isinstance(value, list) or not value:
        raise _PendingSchemaError("plan 不得为空")
    out: list = []
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise _PendingSchemaError(f"plan[{index}] 非对象")
        kind = item.get("kind")
        if kind == "knowledge":
            if set(item) != {
                "kind", "uid", "slug", "action", "md_path", "expected_md_sha",
            }:
                raise _PendingSchemaError(f"plan[{index}] knowledge 键集非法")
            if item.get("action") not in ("unlink", "quarantine"):
                raise _PendingSchemaError(f"plan[{index}].action 非法")
            for name in ("uid", "slug"):
                if not isinstance(item.get(name), str) or not item[name]:
                    raise _PendingSchemaError(f"plan[{index}].{name} 非法")
            out.append(
                dict(
                    item,
                    md_path=_validate_pending_rel_path(
                        store, item.get("md_path"), f"plan[{index}].md_path"
                    ),
                    expected_md_sha=_validate_pending_sha(
                        item.get("expected_md_sha"),
                        f"plan[{index}].expected_md_sha",
                    ),
                )
            )
        elif kind == "topic":
            if set(item) != {
                "kind", "topic_id", "action", "md_path", "expected_md_sha",
                "dead_hops",
            }:
                raise _PendingSchemaError(f"plan[{index}] topic 键集非法")
            if item.get("action") != "delete_topic":
                raise _PendingSchemaError(f"plan[{index}].action 非法")
            if not isinstance(item.get("topic_id"), str) or not item["topic_id"]:
                raise _PendingSchemaError(f"plan[{index}].topic_id 非法")
            dead = item.get("dead_hops")
            if not isinstance(dead, list):
                raise _PendingSchemaError(f"plan[{index}].dead_hops 非列表")
            dead_out: list = []
            for offset, hop in enumerate(dead):
                if not isinstance(hop, dict) or set(hop) != {"path", "expected_sha"}:
                    raise _PendingSchemaError(
                        f"plan[{index}].dead_hops[{offset}] 键集非法"
                    )
                dead_out.append(
                    {
                        "path": _validate_pending_rel_path(
                            store, hop.get("path"),
                            f"plan[{index}].dead_hops[{offset}].path",
                        ),
                        "expected_sha": _validate_pending_sha(
                            hop.get("expected_sha"),
                            f"plan[{index}].dead_hops[{offset}].expected_sha",
                        ),
                    }
                )
            out.append(
                dict(
                    item,
                    md_path=_validate_pending_rel_path(
                        store, item.get("md_path"), f"plan[{index}].md_path"
                    ),
                    expected_md_sha=_validate_pending_sha(
                        item.get("expected_md_sha"),
                        f"plan[{index}].expected_md_sha",
                    ),
                    dead_hops=dead_out,
                )
            )
        else:
            raise _PendingSchemaError(f"plan[{index}].kind 非法: {kind!r}")
    return out


def _validate_tombstone_pending(store: StoreContext, data) -> dict:
    """严格 v:2 schema：拒 bool/float/缺键/未知键/越界路径（design §3.5.7）。"""
    if not isinstance(data, dict):
        raise _PendingSchemaError("日志顶层非对象")
    version = data.get("v")
    if type(version) is not int or version != _TOMBSTONE_PENDING_VERSION:
        raise _PendingSchemaError(
            f"日志版本非法（要求 v={_TOMBSTONE_PENDING_VERSION}）"
        )
    op = data.get("op")
    if op not in _TOMBSTONE_PENDING_OPS:
        raise _PendingSchemaError(f"日志 op 非法: {op!r}")
    allowed = {
        "v", "op", "ledger", "expected_ledger_sha", "target_ledger_sha",
        "deferred",
    }
    if op in ("k_delete", "k_merge"):
        allowed.add("deleted_uids")
    if op == "delete":
        allowed.add("topic_ids")
    if op == "k_merge":
        allowed |= {
            "dst_k_uid", "dst_slug", "new_rev_oid", "old_dst_md_path",
            "old_dst_md", "old_dst_md_sha", "new_dst_md_sha", "new_krev_path",
            "created_krev", "new_krev_sha",
        }
    if op == "import_propagate":
        allowed.add("plan")
    unknown = set(data) - allowed
    if unknown:
        raise _PendingSchemaError(f"未知键: {sorted(unknown)}")

    if op in ("k_delete", "delete"):
        key = "deleted_uids" if op == "k_delete" else "topic_ids"
        items = data.get(key)
        if not isinstance(items, list) or not items or any(
            not isinstance(item, str) or not item for item in items
        ):
            raise _PendingSchemaError(f"{key} 非空缺失/非法")
        _validate_pending_ledger(store, data.get("ledger"), "ledger", allow_empty=False)
        _validate_pending_sha(
            data.get("expected_ledger_sha"), "expected_ledger_sha", allow_missing=True
        )
        _validate_pending_sha(data.get("target_ledger_sha"), "target_ledger_sha")
        _validate_pending_deferred(store, data.get("deferred"))
        return data

    if op == "k_merge":
        if not isinstance(data.get("dst_k_uid"), str) or not data["dst_k_uid"]:
            raise _PendingSchemaError("dst_k_uid 非法")
        if not isinstance(data.get("dst_slug"), str) or not data["dst_slug"]:
            raise _PendingSchemaError("dst_slug 非法")
        new_oid = data.get("new_rev_oid")
        if not isinstance(new_oid, str) or not new_oid.startswith("v1:"):
            raise _PendingSchemaError("new_rev_oid 非法（要求 v1: 前缀）")
        _validate_pending_rel_path(
            store, data.get("old_dst_md_path"), "old_dst_md_path"
        )
        if not isinstance(data.get("old_dst_md"), str):
            raise _PendingSchemaError("old_dst_md 非字符串")
        _validate_pending_sha(data.get("old_dst_md_sha"), "old_dst_md_sha")
        _validate_pending_sha(data.get("new_dst_md_sha"), "new_dst_md_sha")
        _validate_pending_rel_path(
            store, data.get("new_krev_path"), "new_krev_path"
        )
        if type(data.get("created_krev")) is not bool:
            raise _PendingSchemaError("created_krev 非布尔")
        _validate_pending_sha(data.get("new_krev_sha"), "new_krev_sha")
        deleted = data.get("deleted_uids")
        if not isinstance(deleted, list) or not deleted or any(
            not isinstance(item, str) or not item for item in deleted
        ):
            raise _PendingSchemaError("deleted_uids 非空缺失/非法")
        ledger = _validate_pending_ledger(
            store, data.get("ledger"), "ledger", allow_empty=True
        )
        if ledger:
            _validate_pending_sha(
                data.get("expected_ledger_sha"),
                "expected_ledger_sha",
                allow_missing=True,
            )
            _validate_pending_sha(data.get("target_ledger_sha"), "target_ledger_sha")
        elif "expected_ledger_sha" in data:
            _validate_pending_sha(
                data.get("expected_ledger_sha"),
                "expected_ledger_sha",
                allow_missing=True,
            )
            _validate_pending_sha(data.get("target_ledger_sha"), "target_ledger_sha")
        _validate_pending_deferred(store, data.get("deferred"))
        return data

    _validate_pending_ledger(store, data.get("ledger"), "ledger", allow_empty=False)
    _validate_pending_sha(
        data.get("expected_ledger_sha"), "expected_ledger_sha", allow_missing=True
    )
    _validate_pending_sha(data.get("target_ledger_sha"), "target_ledger_sha")
    _validate_pending_plan(store, data.get("plan"))
    return data


def write_tombstone_pending(store: StoreContext, pending: dict) -> None:
    """落盘 pending 日志：先幂等补齐 .gitignore 再按 v:2 schema 自校验。"""
    store.ensure_gitignore()
    try:
        _validate_tombstone_pending(store, pending)
    except _PendingSchemaError as exc:
        raise InvalidInput(f"pending 日志 schema 非法（拒绝落盘）: {exc}")
    atomic_write_text(
        store.root / _TOMBSTONE_PENDING_NAME,
        json.dumps(pending, ensure_ascii=False, sort_keys=True) + "\n",
    )


def _clear_tombstone_pending(store: StoreContext) -> None:
    (store.root / _TOMBSTONE_PENDING_NAME).unlink(missing_ok=True)


def complete_tombstone_pending(store: StoreContext, pending: dict) -> None:
    """commit 成功后收口：写台账 → 删 deferred 文件 → 清日志（异常时日志保留）。"""
    ledger = pending.get("ledger")
    if isinstance(ledger, dict) and ledger:
        write_tombstone_ledger(store, ledger)
    for item in pending.get("deferred") or []:
        path = _pending_join(store, item["path"])
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            raise InvalidInput(
                "待处理删除 unlink 失败（失败关闭，日志保留待重试）: "
                f"{item['path']}: {exc}"
            )
    _clear_tombstone_pending(store)


def assert_no_stuck_tombstone_pending(store: StoreContext) -> None:
    """无状态门禁：`ensure_store_healthy` 返回后日志仍存在即失败关闭 exit 7。"""
    if (store.root / _TOMBSTONE_PENDING_NAME).is_file():
        raise InvalidInput(
            {
                "detail": "检测到卡住的墓碑 pending 日志，写命令已冻结",
                "pending": str(store.root / _TOMBSTONE_PENDING_NAME),
                "hint": "td doctor --pending status 诊断；forward 收敛或 abort --yes 脱困",
            }
        )


def _pending_ledger_cas_check(store: StoreContext, data: dict) -> None:
    ledger = data.get("ledger")
    if not isinstance(ledger, dict) or not ledger:
        return
    expected = data.get("expected_ledger_sha")
    target = data.get("target_ledger_sha")
    actual = file_sha256(store.tombstones_path)
    if actual not in (expected, target):
        raise _PendingStuck(
            "墓碑台账 CAS 失配（拒绝覆盖外部篡改台账）: "
            f"actual={actual[:12]}…"
        )


def _pending_file_preflight(store: StoreContext, data: dict) -> None:
    """全量指纹预检（主题 md/dead_hops 严格；知识失配允许隔离、krev 失配允许跳过）。

    必须在任何写盘/删除动作之前完成；任一主题 md 或 hop 失配即转卡住、保留现场。
    """
    for item in data.get("deferred") or []:
        rel = item["path"]
        actual = file_sha256(_pending_join(store, rel))
        if actual == "MISSING" or actual == item.get("expected_sha"):
            continue
        if rel.startswith("k_revs/") or rel.startswith("knowledge/"):
            continue
        raise _PendingStuck(f"pending 目标指纹失配: {rel}")
    for item in data.get("plan") or []:
        if not isinstance(item, dict) or item.get("kind") != "topic":
            continue
        md_rel = str(item.get("md_path", ""))
        md_actual = file_sha256(_pending_join(store, md_rel))
        if md_actual not in ("MISSING", str(item.get("expected_md_sha", ""))):
            raise _PendingStuck(f"import 传播 Topic md 指纹失配: {md_rel}")
        for hop in item.get("dead_hops") or []:
            hop_rel = str(hop.get("path", ""))
            hop_actual = file_sha256(_pending_join(store, hop_rel))
            if hop_actual not in ("MISSING", str(hop.get("expected_sha", ""))):
                raise _PendingStuck(f"import 传播 hop 指纹失配: {hop_rel}")


def _consume_deferred_entry(store: StoreContext, item: dict) -> None:
    rel = item["path"]
    path = _pending_join(store, rel)
    actual = file_sha256(path)
    if actual == "MISSING":
        return
    if actual == item.get("expected_sha"):
        try:
            path.unlink()
        except OSError as exc:
            raise InvalidInput(
                f"待处理删除 unlink 失败（失败关闭，日志保留待重试）: {rel}: {exc}"
            )
        return
    if rel.startswith("k_revs/"):
        return  # 缓冲分片失配：跳过报告，既不隔离也不报错
    if rel.startswith("knowledge/"):
        target = _quarantine_knowledge(
            store, path, actual[:8], [], "pending 指纹失配隔离"
        )
        if target is None:
            raise InvalidInput(
                f"pending 指纹失配且隔离失败（失败关闭，日志保留）: {rel}"
            )
        return
    raise InvalidInput(f"pending 目标指纹失配（失败关闭）: {rel}")


def _apply_pending_files(store: StoreContext, data: dict) -> None:
    ledger = data.get("ledger")
    if isinstance(ledger, dict) and ledger:
        write_tombstone_ledger(store, ledger)
    for item in data.get("deferred") or []:
        _consume_deferred_entry(store, item)


def _rollback_pending_merge(store: StoreContext, data: dict) -> None:
    """k_merge 未提交回滚四分支：命中旧稿跳过、命中新稿/缺失还原、第三方先隔离再还原。"""
    dst_path = _pending_join(store, data["old_dst_md_path"])
    old_md = data["old_dst_md"]
    old_sha = data["old_dst_md_sha"]
    new_sha = data["new_dst_md_sha"]
    actual = file_sha256(dst_path)
    text_sha = None
    if dst_path.is_file():
        try:
            text_sha = sha256_text(dst_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError):
            text_sha = None
    if actual == old_sha or text_sha == sha256_text(old_md):
        pass  # 已是原稿：跳过写盘
    elif actual == new_sha or actual == "MISSING":
        atomic_write_text(dst_path, old_md)
    else:
        uid8 = str(data.get("dst_k_uid", ""))[:8] or (actual or "missing")[:8]
        target = _quarantine_knowledge(
            store, dst_path, uid8, [], "合并回滚检测到第三方改稿"
        )
        if target is None:
            # 隔离失败：绝不写回旧稿覆盖第三方原文，保留日志 fail-closed
            raise InvalidInput(
                "合并回滚第三方稿隔离失败（失败关闭，日志保留）："
                f"{data.get('old_dst_md_path')}"
            )
        atomic_write_text(dst_path, old_md)
    krev_path = _pending_join(store, data["new_krev_path"])
    if data.get("created_krev") and file_sha256(krev_path) == data["new_krev_sha"]:
        try:
            krev_path.unlink()
        except OSError as exc:
            raise InvalidInput(
                f"合并回滚删除 krev 失败（失败关闭，日志保留待重试）: {exc}"
            )


def _propagation_topic_preflight(store: StoreContext, plan: list) -> None:
    """传播计划主题 md/dead_hops 全量预检（任何文件动作之前；失配即失败关闭）。"""
    for item in plan:
        if not isinstance(item, dict) or item.get("kind") != "topic":
            continue
        md_path = _pending_join(store, str(item.get("md_path", "")))
        if file_sha256(md_path) not in ("MISSING", str(item.get("expected_md_sha", ""))):
            raise InvalidInput(
                f"Topic 传播指纹失配（失败关闭）: {item.get('topic_id')}"
            )
        for hop in item.get("dead_hops") or []:
            hop_path = _pending_join(store, str(hop.get("path", "")))
            if file_sha256(hop_path) not in ("MISSING", str(hop.get("expected_sha", ""))):
                raise InvalidInput(
                    f"hop 传播指纹失配（失败关闭）: {hop.get('path')}"
                )


def execute_propagation_plan(
    store: StoreContext, conn: sqlite3.Connection | None, plan: list
) -> tuple[list, list, list, list]:
    """执行 import 传播计划（幂等、指纹守卫、失败关闭）；conn 为空仅做文件动作。"""
    _propagation_topic_preflight(store, plan)
    deleted: list = []
    quarantined: list = []
    blocked: list = []
    reports: list = []
    for item in plan:
        if not isinstance(item, dict):
            continue
        if str(item.get("kind", "knowledge")) == "knowledge":
            uid = str(item.get("uid", ""))
            slug = str(item.get("slug", ""))
            rel = str(item.get("md_path", ""))
            path = _pending_join(store, rel)
            actual = file_sha256(path)
            expected = str(item.get("expected_md_sha", ""))
            if actual != "MISSING":
                if actual == expected and str(item.get("action")) == "unlink":
                    try:
                        path.unlink()
                    except OSError as exc:
                        raise InvalidInput(
                            f"删除传播 unlink 失败（失败关闭）: {slug}: {exc}"
                        )
                    deleted.append(slug)
                else:
                    target = _quarantine_knowledge(
                        store, path, uid[:8] or actual[:8], reports,
                        reason="墓碑 Delete-Wins 非同头/指纹失配隔离",
                    )
                    if target is None:
                        raise InvalidInput(
                            f"删除传播隔离失败（失败关闭）: {slug}"
                        )
                    quarantined.append(target.name)
                    blocked.append(slug)
            if conn is not None and uid:
                conn.execute("DELETE FROM knowledge_docs WHERE k_uid=?", (uid,))
                conn.execute(
                    "DELETE FROM knowledge_edges WHERE src_k_uid=? OR dst_k_uid=?",
                    (uid, uid),
                )
                conn.execute(
                    "DELETE FROM knowledge_absorbed WHERE absorbed_uid=?", (uid,)
                )
                conn.execute(
                    "DELETE FROM topic_knowledge_refs WHERE k_uid=?", (uid,)
                )
        else:
            topic_id = str(item.get("topic_id", ""))
            md_path = _pending_join(store, str(item.get("md_path", "")))
            expected = str(item.get("expected_md_sha", ""))
            actual = file_sha256(md_path)
            if actual not in ("MISSING", expected):
                raise InvalidInput(f"Topic 传播指纹失配（失败关闭）: {topic_id}")
            if actual == expected:
                try:
                    md_path.unlink()
                except OSError as exc:
                    raise InvalidInput(
                        f"Topic 删除传播 unlink 失败（失败关闭）: {topic_id}: {exc}"
                    )
            for hop in item.get("dead_hops") or []:
                hop_path = _pending_join(store, str(hop.get("path", "")))
                hop_actual = file_sha256(hop_path)
                if hop_actual not in ("MISSING", str(hop.get("expected_sha", ""))):
                    raise InvalidInput(
                        f"hop 传播指纹失配（失败关闭）: {hop.get('path')}"
                    )
                if hop_actual != "MISSING":
                    try:
                        hop_path.unlink()
                    except OSError as exc:
                        raise InvalidInput(
                            f"hop 删除传播 unlink 失败（失败关闭）: {exc}"
                        )
            if conn is not None and topic_id:
                conn.execute("DELETE FROM topics WHERE topic_id=?", (topic_id,))
            deleted.append(topic_id)
    return deleted, quarantined, blocked, reports


def _probe_kmerge_disk_state(store: StoreContext, data: dict) -> str:
    dst_path = _pending_join(store, data["old_dst_md_path"])
    actual = file_sha256(dst_path)
    old_sha = data["old_dst_md_sha"]
    old_text_sha = sha256_text(data["old_dst_md"])
    if actual == data["new_dst_md_sha"]:
        return "committed"
    if actual in (old_sha, old_text_sha, "MISSING"):
        return "uncommitted"
    return "uncommitted"  # 第三方改稿：回滚分支先隔离再还原


def _probe_pending_db_state(store: StoreContext, data: dict) -> tuple[str, str]:
    """只读核心表探针（严禁在日志收敛前执行任何索引 DDL）。"""
    op = str(data.get("op", ""))
    if op == "import_propagate":
        return "forward", "import_propagate 恒向前收敛"
    if not store.db_path.is_file():
        if op == "k_merge":
            return _probe_kmerge_disk_state(store, data), "topicdock.db 缺失：磁盘兜底"
        return "forward", "topicdock.db 缺失：磁盘与台账确定性兜底"
    try:
        probe = sqlite3.connect(
            "file:" + str(store.db_path) + "?mode=ro", uri=True
        )
        probe.row_factory = sqlite3.Row
    except sqlite3.Error as exc:
        if op == "k_merge":
            return _probe_kmerge_disk_state(store, data), f"DB 不可读: {exc}"
        return "forward", f"DB 不可读: {exc}"
    try:
        assert_db_schema_supported(probe)
        check = probe.execute("PRAGMA quick_check").fetchone()
        if check is None or str(check[0]).lower() != "ok":
            if op == "k_merge":
                return _probe_kmerge_disk_state(store, data), "quick_check 非 ok：磁盘兜底"
            return "forward", "quick_check 非 ok：磁盘与台账确定性兜底"
        if op in ("k_delete", "delete"):
            if op == "k_delete":
                table, column, key = "knowledge_docs", "k_uid", "deleted_uids"
            else:
                table, column, key = "topics", "topic_id", "topic_ids"
            ids = [str(item) for item in dict.fromkeys(data.get(key) or [])]
            marks = ",".join("?" * len(ids))
            count = int(
                probe.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE {column} IN ({marks})",
                    ids,
                ).fetchone()[0]
            )
            if count == 0:
                return "committed", "核心表 COUNT == 0：已提交"
            if count == len(ids):
                return "uncommitted", "核心表 COUNT == 全部：未提交"
            return "mixed", f"核心表混合态 COUNT={count}/{len(ids)}"
        # k_merge
        dst_uid = str(data.get("dst_k_uid", ""))
        src_uids = [str(item) for item in data.get("deleted_uids") or []]
        dst_row = probe.execute(
            "SELECT head_rev_oid FROM knowledge_docs WHERE k_uid=?", (dst_uid,)
        ).fetchone()
        dst_committed = (
            dst_row is not None
            and str(dst_row["head_rev_oid"]) == str(data.get("new_rev_oid", ""))
        )
        src_present = False
        if src_uids:
            marks = ",".join("?" * len(src_uids))
            src_count = int(
                probe.execute(
                    "SELECT COUNT(*) FROM knowledge_docs WHERE k_uid IN "
                    f"({marks})",
                    src_uids,
                ).fetchone()[0]
            )
            src_present = src_count > 0
        if dst_committed and not src_present:
            return "committed", "dst 已前进且 src 不在库：已提交"
        if not dst_committed and src_present:
            return "uncommitted", "dst 未前进且 src 在库：未提交"
        return "mixed", "k_merge 混合态：转卡住冻结"
    except sqlite3.DatabaseError as exc:
        if op == "k_merge":
            return _probe_kmerge_disk_state(store, data), f"核心表不可读: {exc}"
        return "forward", f"核心表不可读: {exc}"
    finally:
        probe.close()


def _sync_pending_tombstone_table(store: StoreContext, data: dict) -> None:
    ledger = data.get("ledger")
    if not isinstance(ledger, dict) or not ledger or not store.db_path.is_file():
        return
    try:
        conn = sqlite3.connect(str(store.db_path))
        conn.row_factory = sqlite3.Row
    except sqlite3.DatabaseError:
        return
    try:
        _sync_knowledge_tombstones_table(conn, ledger)
        conn.commit()
    except sqlite3.DatabaseError:
        pass  # 核心表不可用：后续冷重建会以台账为真相源补齐
    finally:
        conn.close()


def _execute_pending_decision(
    store: StoreContext, data: dict, state: str
) -> str:
    op = str(data.get("op", ""))
    if op == "import_propagate":
        ledger = data.get("ledger")
        if isinstance(ledger, dict) and ledger:
            write_tombstone_ledger(store, ledger)
        execute_propagation_plan(store, None, data.get("plan") or [])
        rebuild_db_from_markdown(store, _skip_pending=True)
        _clear_tombstone_pending(store)
        return "import_propagate 已向前收敛并冷重建"
    if op == "k_merge" and state == "uncommitted":
        _rollback_pending_merge(store, data)
        _clear_tombstone_pending(store)
        return "k_merge 未提交：已回滚 dst 并保留 src"
    if op in ("k_delete", "delete") and state == "uncommitted":
        # 未提交：DB 已回滚、文件未删、台账未写 → 保留实体，仅清日志
        _clear_tombstone_pending(store)
        return f"{op} 未提交：实体保留，仅清理日志"
    _apply_pending_files(store, data)
    _sync_pending_tombstone_table(store, data)
    _clear_tombstone_pending(store)
    if state == "forward":
        return f"{op} 已按磁盘/台账兜底向前收敛"
    return f"{op} 已提交：台账与 deferred 收口完成"


def _consume_tombstone_pending(store: StoreContext) -> dict:
    """统一消费 v:2 日志：converged（已清日志）/ stuck（保留日志冻结写入）。"""
    _raise_on_newer_schema(store)
    path = store.root / _TOMBSTONE_PENDING_NAME
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        # 读取异常与语法损坏/ schema 非法分列：调用方据此判断 A-strict
        return {
            "status": "stuck",
            "parse_ok": False,
            "schema_ok": False,
            "read_error": True,
            "detail": f"日志读取异常（保留待人工处置）: {exc}",
        }
    try:
        data = json.loads(raw)
    except ValueError as exc:
        return {
            "status": "stuck",
            "parse_ok": False,
            "schema_ok": False,
            "read_error": False,
            "detail": f"日志损坏不可解析（保留待人工处置）: {exc}",
        }
    try:
        _validate_tombstone_pending(store, data)
    except _PendingSchemaError as exc:
        return {
            "status": "stuck",
            "parse_ok": True,
            "schema_ok": False,
            "read_error": False,
            "data": data,
            "detail": f"日志 schema 非法（保留待人工处置）: {exc}",
        }
    state, state_detail = _probe_pending_db_state(store, data)
    if state == "mixed":
        return {
            "status": "stuck",
            "parse_ok": True,
            "schema_ok": True,
            "data": data,
            "db_state": state,
            "detail": state_detail,
        }
    try:
        _pending_ledger_cas_check(store, data)
        _pending_file_preflight(store, data)
    except _PendingStuck as exc:
        return {
            "status": "stuck",
            "parse_ok": True,
            "schema_ok": True,
            "data": data,
            "db_state": state,
            "detail": str(exc),
        }
    try:
        detail = _execute_pending_decision(store, data, state)
    except (OSError, InvalidInput) as exc:
        return {
            "status": "stuck",
            "parse_ok": True,
            "schema_ok": True,
            "data": data,
            "db_state": state,
            "detail": f"收敛过程中失败（日志保留待重试）: {exc}",
        }
    return {
        "status": "converged",
        "parse_ok": True,
        "schema_ok": True,
        "db_state": state,
        "detail": detail,
    }


def _pending_suppression_overlay(store: StoreContext) -> dict | None:
    """卡住态：从合法 v:2 日志抽取抑制 ID 与覆盖台账（不可解析返回 None）。"""
    path = store.root / _TOMBSTONE_PENDING_NAME
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        _validate_tombstone_pending(store, data)
    except (OSError, ValueError, _PendingSchemaError):
        return None
    op = str(data.get("op", ""))
    suppressed_k: set = set()
    suppressed_topics: set = set()
    if op in ("k_delete", "k_merge"):
        suppressed_k = {str(item) for item in data.get("deleted_uids") or []}
    elif op == "delete":
        suppressed_topics = {str(item) for item in data.get("topic_ids") or []}
    else:
        for item in data.get("plan") or []:
            if item.get("kind") == "knowledge":
                suppressed_k.add(str(item.get("uid", "")))
            else:
                suppressed_topics.add(str(item.get("topic_id", "")))
    overlay = data.get("ledger")
    declared: set = set()
    for item in data.get("deferred") or []:
        declared.add(str(item.get("path", "")))
    old_dst = data.get("old_dst_md_path")
    if isinstance(old_dst, str):
        declared.add(old_dst)
    for item in data.get("plan") or []:
        if not isinstance(item, dict):
            continue
        declared.add(str(item.get("md_path", "")))
        for hop in item.get("dead_hops") or []:
            declared.add(str(hop.get("path", "")))
    return {
        "suppressed_k_uids": {uid for uid in suppressed_k if uid},
        "suppressed_topic_ids": {tid for tid in suppressed_topics if tid},
        "overlay_ledger": dict(overlay) if isinstance(overlay, dict) else {},
        "declared_paths": {rel for rel in declared if rel},
    }


def _pending_doctor_targets(store: StoreContext, data: dict) -> list:
    rows: list = []
    for item in data.get("deferred") or []:
        rows.append(
            {
                "kind": "deferred",
                "path": item["path"],
                "expected_sha": item["expected_sha"],
                "actual_sha": file_sha256(_pending_join(store, item["path"])),
            }
        )
    for item in data.get("plan") or []:
        if item.get("kind") == "knowledge":
            rows.append(
                {
                    "kind": "knowledge",
                    "path": item["md_path"],
                    "expected_sha": item["expected_md_sha"],
                    "actual_sha": file_sha256(
                        _pending_join(store, item["md_path"])
                    ),
                }
            )
        elif item.get("kind") == "topic":
            rows.append(
                {
                    "kind": "topic",
                    "path": item["md_path"],
                    "expected_sha": item["expected_md_sha"],
                    "actual_sha": file_sha256(
                        _pending_join(store, item["md_path"])
                    ),
                }
            )
            for hop in item.get("dead_hops") or []:
                rows.append(
                    {
                        "kind": "hop",
                        "path": hop["path"],
                        "expected_sha": hop["expected_sha"],
                        "actual_sha": file_sha256(_pending_join(store, hop["path"])),
                    }
                )
    return rows


def _pending_observed_hints(data) -> dict:
    """纯展示：尽力列出 schema 非法日志中可辨认的目标 ID（绝不参与抑制/改盘）。"""
    hints: dict = {}
    if not isinstance(data, dict):
        return hints
    if isinstance(data.get("op"), str):
        hints["op"] = data["op"]
    for key in ("deleted_uids", "topic_ids"):
        value = data.get(key)
        if isinstance(value, list):
            hints[key] = [
                str(item) for item in value
                if isinstance(item, (str, int)) and not isinstance(item, bool)
            ][:50]
    ledger = data.get("ledger")
    if isinstance(ledger, dict):
        hints["ledger_uids"] = sorted(str(uid) for uid in ledger)[:50]
    plan = data.get("plan")
    if isinstance(plan, list):
        plan_uids: list = []
        plan_topics: list = []
        for item in plan:
            if not isinstance(item, dict):
                continue
            if item.get("kind") == "knowledge" and isinstance(
                item.get("uid"), str
            ):
                plan_uids.append(item["uid"])
            if item.get("kind") == "topic" and isinstance(
                item.get("topic_id"), str
            ):
                plan_topics.append(item["topic_id"])
        if plan_uids:
            hints["plan_uids"] = plan_uids[:50]
        if plan_topics:
            hints["plan_topic_ids"] = plan_topics[:50]
    return hints


def _pending_status_payload(store: StoreContext) -> dict:
    """`td doctor --pending status`：纯只读零写盘诊断。"""
    path = store.root / _TOMBSTONE_PENDING_NAME
    if not path.is_file():
        return {
            "status": "OK",
            "action": "status",
            "exists": False,
            "note": "不存在待处理的墓碑 pending 日志",
        }
    base = {"status": "OK", "action": "status", "exists": True}
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        return dict(
            base, parsed=False, schema_ok=False,
            detail=f"日志读取异常: {exc}",
        )
    try:
        data = json.loads(raw)
        parsed = True
    except ValueError as exc:
        return dict(
            base, parsed=False, schema_ok=False, detail=f"日志不可解析: {exc}"
        )
    if not isinstance(data, dict):
        return dict(
            base, parsed=True, schema_ok=False,
            observed_hints={},
            detail="日志顶层非对象",
        )
    try:
        _validate_tombstone_pending(store, data)
        schema_ok = True
    except _PendingSchemaError as exc:
        return dict(
            base,
            parsed=parsed,
            schema_ok=False,
            version=data.get("v"),
            op=data.get("op"),
            observed_hints=_pending_observed_hints(data),
            detail=f"日志 schema 非法: {exc}",
        )
    state, state_detail = _probe_pending_db_state(store, data)
    ledger = data.get("ledger") or {}
    actual_ledger_sha = file_sha256(store.tombstones_path)
    targets = _pending_doctor_targets(store, data)
    return dict(
        base,
        parsed=parsed,
        schema_ok=schema_ok,
        version=data.get("v"),
        op=data.get("op"),
        db_state=state,
        db_detail=state_detail,
        ledger_sha={
            "expected": data.get("expected_ledger_sha"),
            "target": data.get("target_ledger_sha"),
            "actual": actual_ledger_sha,
        },
        targets=targets,
        detail="只读诊断完成（未改动任何文件）",
    )


def _pending_forward_preconditions(store: StoreContext, data: dict) -> dict:
    """forward 三重前置：严格 v:2 / 台账可读 / k_merge dst 指纹命中新稿。"""
    _validate_tombstone_pending(store, data)  # ① 可解析且严格 v:2
    read_tombstone_ledger_strict(store)  # ② 台账未损坏
    if str(data.get("op", "")) == "k_merge":  # ③ 合并必须已落地
        actual = file_sha256(_pending_join(store, data["old_dst_md_path"]))
        if actual != data["new_dst_md_sha"]:
            raise _PendingStuck(
                "k_merge 未落地：dst md 指纹未命中 new_dst_md_sha"
            )
    return data


def _force_forward_pending(store: StoreContext, data: dict) -> dict:
    """显式 forward：并入台账、隔离失配文件、冷重建后删日志。"""
    current = read_tombstone_ledger_strict(store)
    merged = dict(current)
    journal_ledger = data.get("ledger")
    if isinstance(journal_ledger, dict):
        for uid, entry in journal_ledger.items():
            merged[uid] = _merge_tombstone_entry(merged.get(uid), entry)
    quarantined: list = []
    for item in data.get("deferred") or []:
        rel = item["path"]
        path = _pending_join(store, rel)
        actual = file_sha256(path)
        if actual == "MISSING":
            continue
        if actual == item["expected_sha"]:
            try:
                path.unlink()
            except OSError as exc:
                raise InvalidInput(
                    f"forward 删除失败（失败关闭，日志保留）: {rel}: {exc}"
                )
            continue
        if rel.startswith("k_revs/"):
            continue
        if rel.startswith("knowledge/"):
            target = _quarantine_knowledge(
                store, path, actual[:8], [], "doctor forward 指纹失配隔离"
            )
            if target is None:
                raise InvalidInput(
                    f"forward 隔离失败（失败关闭，日志保留）: {rel}"
                )
            quarantined.append(target.name)
            continue
        target = _quarantine_topic_file(store, path, actual[:8])
        quarantined.append(target.name)
    for item in data.get("plan") or []:
        if item.get("kind") == "topic":
            md_path = _pending_join(store, str(item.get("md_path", "")))
            actual = file_sha256(md_path)
            if actual not in ("MISSING", str(item.get("expected_md_sha", ""))):
                quarantined.append(
                    _quarantine_topic_file(store, md_path, actual[:8]).name
                )
            for hop in item.get("dead_hops") or []:
                hop_path = _pending_join(store, str(hop.get("path", "")))
                hop_actual = file_sha256(hop_path)
                if hop_actual not in ("MISSING", str(hop.get("expected_sha", ""))):
                    quarantined.append(
                        _quarantine_topic_file(store, hop_path, hop_actual[:8]).name
                    )
        execute_propagation_plan(store, None, [item])
    if merged or journal_ledger:
        write_tombstone_ledger(store, merged)
    rebuild_db_from_markdown(store, _skip_pending=True)
    _clear_tombstone_pending(store)
    return {
        "status": "OK",
        "action": "forward",
        "repaired": True,
        "ledger_entries": len(merged),
        "quarantined": quarantined,
        "detail": "已并入台账、隔离失配文件并冷重建，随后删除日志",
    }


def _quarantine_topic_file(
    store: StoreContext, path: Path, suffix: str
) -> Path:
    """主题/hop 失配隔离：`<stem>-<sha8>.md.corrupt`（已由 *.corrupt 忽略）。"""
    store.ensure_gitignore()
    path = Path(path)
    base = f"{path.stem}-{suffix or 'corrupt'}"
    target = path.with_name(base + path.suffix + ".corrupt")
    counter = 1
    while target.exists():
        target = path.with_name(f"{base}-{counter}{path.suffix}.corrupt")
        counter += 1
    try:
        path.rename(target)
    except OSError as exc:
        raise InvalidInput(f"forward 隔离失败（失败关闭）: {path.name}: {exc}")
    return target


def _invalid_pending_abort_warning(detail: str) -> str:
    return (
        "只读预览：日志非法（" + detail + "）。请先运行 "
        "td doctor --pending status 查看 observed_hints；带 --yes 归档解冻后，"
        "后续自愈/冷重建可能重新纳管磁盘上残留的已删实体"
        "（DB 缺失或损坏时冷重建将纳管全部磁盘实体；DB 完好时步骤 ③ 会重新纳管残留 Topic），"
        "已提交但未落台账的墓碑将被放弃，需在解冻后重新执行 td delete / td k delete "
        "补写墓碑（本地 .topicdock-published.json 仍在）"
    )


def doctor_pending_action(
    store: StoreContext, action: str, yes: bool
) -> dict:
    """`td doctor --pending status|forward|abort [--yes]` 三态脱困（P4）。"""
    if action == "status":
        return _pending_status_payload(store)
    path = store.root / _TOMBSTONE_PENDING_NAME
    if action == "forward":
        if not path.is_file():
            raise InvalidInput({
                "detail": "不存在待处理的墓碑 pending 日志",
                "action": "forward",
            })
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise InvalidInput({
                "detail": f"日志不可解析：{exc}；请改用 td doctor --pending abort --yes",
                "action": "forward",
            })
        try:
            _pending_forward_preconditions(store, data)
        except _PendingSchemaError as exc:
            raise InvalidInput({
                "detail": f"日志 schema 非法：{exc}；请改用 td doctor --pending abort --yes",
                "action": "forward",
            })
        except _PendingStuck as exc:
            raise InvalidInput({"detail": str(exc), "action": "forward"})
        return _force_forward_pending(store, data)
    if action == "abort":
        if not path.is_file():
            raise InvalidInput({
                "detail": "不存在待处理的墓碑 pending 日志",
                "action": "abort",
            })
        if not yes:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                return {
                    "status": "OK",
                    "action": "abort",
                    "applied": False,
                    "warning": _invalid_pending_abort_warning(f"不可解析: {exc}"),
                }
            try:
                _validate_tombstone_pending(store, data)
            except _PendingSchemaError as exc:
                return {
                    "status": "OK",
                    "action": "abort",
                    "applied": False,
                    "observed_hints": _pending_observed_hints(data),
                    "warning": _invalid_pending_abort_warning(f"schema 非法: {exc}"),
                }
            state, _detail = _probe_pending_db_state(store, data)
            warning = "只读预览：带 --yes 将把日志归档为 .corrupt 并运行常规自愈"
            if state == "committed":
                warning += "；日志合法且已提交，中止将放弃待补写墓碑"
            elif state == "uncommitted":
                warning += "；日志合法但未提交，中止将丢弃回滚信息"
            return {
                "status": "OK",
                "action": "abort",
                "applied": False,
                "warning": warning,
            }
        archived = _archive_pending_journal(store, path)
        try:
            conn, reports = ensure_store_healthy(store)
            try:
                conn.commit()
            finally:
                conn.close()
        except UnsupportedSchemaVersion as exc:
            # 版本门禁语义（类型/exit 6）不变，但详情必须附已归档文件名
            wrapped = UnsupportedSchemaVersion(
                f"{exc}；日志已归档为 {archived.name}"
            )
            wrapped.archived = archived.name
            raise wrapped from exc
        except InvalidInput as exc:
            detail = exc.args[0] if exc.args else "INVALID_INPUT"
            raise InvalidInput({
                "action": "abort",
                "archived": archived.name,
                "detail": (
                    f"日志已归档为 {archived.name}，但随后的自愈失败: {detail}"
                ),
            })
        except Exception as exc:
            raise InvalidInput({
                "action": "abort",
                "archived": archived.name,
                "detail": (
                    f"日志已归档为 {archived.name}，但随后的自愈失败: "
                    f"{type(exc).__name__}: {exc}"
                ),
            })
        return {
            "status": "OK",
            "action": "abort",
            "applied": True,
            "archived": archived.name,
            "checks": reports,
        }
    raise InvalidInput({"detail": f"未知 pending 动作: {action!r}"})


def _archive_pending_journal(store: StoreContext, path: Path) -> Path:
    store.ensure_gitignore()
    target = path.with_name(path.name + ".corrupt")
    counter = 1
    while target.exists():
        target = path.with_name(f"{path.name}-{counter}.corrupt")
        counter += 1
    try:
        path.rename(target)
    except OSError as exc:
        raise InvalidInput(f"pending 日志归档失败（失败关闭）: {exc}")
    return target


def _md_frontmatter(text: str) -> str:
    """取 md 的 frontmatter 区间（第一对 `---` 之间）；未闭合/无 frontmatter → 空串。"""
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return ""
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            return "\n".join(lines[1:index])
    return ""


def _read_md_frontmatter_head(path: Path) -> str | None:
    """增量读 topic md 至 frontmatter 闭合 `---`（字节上限 64 KiB）。

    返回 frontmatter 文本；无 frontmatter 或未在字节上限内闭合 → `""`（不判定）；
    读失败 / 非 UTF-8 → `None`（不判定，交七步处置）。
    """
    try:
        handle = path.open("rb")
    except OSError:
        return None
    with handle:
        buf = b""
        closed_at = -1
        while len(buf) < _SCHEMA_HEADER_SCAN_LIMIT:
            chunk = handle.read(
                min(_SCHEMA_SCAN_CHUNK, _SCHEMA_HEADER_SCAN_LIMIT - len(buf))
            )
            if not chunk:
                break
            buf += chunk
            lines = _UNIVERSAL_LINE_RE.split(buf)
            if not lines or lines[0].strip() != b"---":
                return ""  # 无 frontmatter
            for index in range(1, len(lines)):
                if lines[index].strip() == b"---":
                    closed_at = index
                    break
            if closed_at >= 0:
                break
    lines = _UNIVERSAL_LINE_RE.split(buf)
    if not buf or not lines or lines[0].strip() != b"---":
        return ""
    if closed_at < 0:
        return ""  # 未在字节上限内闭合：维持现语义不判定
    head = b"\n".join(lines[: closed_at + 1])
    try:
        text = head.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return _md_frontmatter(text)


def _raise_on_newer_schema(
    store: StoreContext, knowledge_paths: list[Path] | None = None
) -> None:
    """版本守卫前置（design §4.2(1)）：任一 md/hop/knowledge md 高于本引擎版本
    → 抛 UnsupportedSchemaVersion；在任何写盘/删盘之前执行，杜绝旧引擎自愈
    销毁新版本数据。文件头读失败（损坏/乱码）不作判定，交七步处置。
    只扫 frontmatter/注释头区间——正文行不参与判定（正文含
    `schema_version: 2` 不得锁死全库）；topic/knowledge 增量读至 frontmatter
    闭合，hop 仅读首行。

    `knowledge_paths` 由单通 `KnowledgeScan` 提供：
    - `None`：冷重建路径，扫描全部 `knowledge/*.md`；
    - 列表：常规自愈路径，只检查不在 `unchanged_slugs` 中的候选文件。
    """
    for md_path in sorted(store.topics_dir.glob("*.md")):
        frontmatter = _read_md_frontmatter_head(md_path)
        if not frontmatter:
            continue
        match = re.search(
            r"^schema_version:\s*(\d+)\s*$", frontmatter, re.MULTILINE
        )
        if match and int(match.group(1)) > SUPPORTED_SCHEMA_VERSION:
            raise UnsupportedSchemaVersion(
                f"topics md schema_version={match.group(1)}: {md_path.name}"
            )
    for hop_path in sorted(store.hops_dir.glob("hop-*.md")):
        try:
            with hop_path.open("r", encoding="utf-8") as handle:
                first_line = handle.readline().rstrip("\r\n")
        except (OSError, UnicodeDecodeError):
            continue
        if not (
            first_line.startswith(_HOP_HEADER_PREFIX)
            and first_line.endswith(_HOP_HEADER_SUFFIX)
        ):
            continue
        try:
            header = json.loads(
                first_line[len(_HOP_HEADER_PREFIX) : -len(_HOP_HEADER_SUFFIX)]
            )
        except ValueError:
            continue
        if not isinstance(header, dict):
            continue  # 非 dict 头交七步按损坏处置，守卫自身不崩
        try:
            version = int(header.get("v", 1))
        except (TypeError, ValueError):
            continue
        if version > SUPPORTED_SCHEMA_VERSION:
            raise UnsupportedSchemaVersion(f"hop v={version}: {hop_path.name}")

    if knowledge_paths is None:
        knowledge_paths = (
            sorted(store.knowledge_dir.glob("*.md"))
            if store.knowledge_dir.is_dir()
            else []
        )
    for md_path in sorted(knowledge_paths):
        frontmatter = _read_md_frontmatter_head(md_path)
        if not frontmatter:
            continue
        match = re.search(
            r"^schema_version:\s*(\d+)\s*$", frontmatter, re.MULTILINE
        )
        if match and int(match.group(1)) > SUPPORTED_SCHEMA_VERSION:
            raise UnsupportedSchemaVersion(
                f"knowledge md schema_version={match.group(1)}: {md_path.name}"
            )


@dataclass
class LoadedHop:
    """已通过合法性校验的 hop 分片（解析结果 + 文件哈希）。"""

    hop: HopDoc
    sha: str
    path: Path


@dataclass
class ReplayedChain:
    """一条 own 链重放产物：文档、条目记录与可入库派生行。"""

    doc: TopicDoc
    hops: list[HopDoc] = field(default_factory=list)  # 时间正序（首跳→head）
    records: dict[str, list[str]] = field(default_factory=dict)  # item_id -> [hop_id]（演进序）
    create_hops: dict[str, str] = field(default_factory=dict)  # item_id -> 初始创建跳
    item_hops_rows: list[tuple] = field(default_factory=list)  # (topic, item, hop, op, seq_order)
    item_links_rows: list[tuple] = field(default_factory=list)
    overturns: dict[str, tuple[str, str]] = field(default_factory=dict)  # R item -> (原立, 推翻)


def _normalize_merkle_extension_header(header: dict) -> None:
    """D8 读侧容错：4 扩展字段现值类型异常 → 安全空默认（不新增缺失键、不回写）。"""
    if "topic_uid" in header and not isinstance(header["topic_uid"], str):
        header["topic_uid"] = ""
    if "parent_oids" in header:
        raw = header["parent_oids"]
        header["parent_oids"] = (
            [str(x) for x in raw] if isinstance(raw, list) else []
        )
    if "origin_oids" in header:
        raw = header["origin_oids"]
        header["origin_oids"] = (
            {str(k): str(v) for k, v in raw.items()}
            if isinstance(raw, dict) else {}
        )
    if "hop_oid" in header and not isinstance(header["hop_oid"], str):
        header["hop_oid"] = ""


def _load_hop(
    store: StoreContext, hop_id: str, cache: dict[str, LoadedHop | None] | None = None
) -> LoadedHop | None:
    """加载并校验 hop 分片；缺失/不可解析/头失配/自环 parent → None（判损坏）。

    `cache` 为单次命令调用内的 `hop_id -> LoadedHop|None` 缓存（trace 批量追根
    共享，同一分片只读盘一次）。单次读盘：raw 字节直接算 SHA-256（与
    `file_sha256` 恒等），再按通用换行语义归一（CRLF 与孤立 `\\r`）后解析。
    """
    key = str(hop_id)
    if cache is not None and key in cache:
        return cache[key]
    loaded = _load_hop_uncached(store, key)
    if cache is not None:
        cache[key] = loaded
    return loaded


def _load_hop_uncached(store: StoreContext, hop_id: str) -> LoadedHop | None:
    if not re.fullmatch(r"H\d+", hop_id):
        return None
    path = store.hops_dir / hop_file_name(hop_id)
    if not path.is_file():
        return None
    try:
        raw = path.read_bytes()
        text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        hop = parse_hop_md(text)
    except (OSError, ValueError):
        return None
    header = hop.header
    for key in _HOP_HEADER_REQUIRED:
        if key not in header:
            return None
    if str(header.get("hop_id", "")) != hop_id:
        return None
    try:
        version = int(header.get("v", 1))
    except (TypeError, ValueError):
        return None
    if version > SUPPORTED_SCHEMA_VERSION:
        return None
    parents = header.get("parents")
    if not isinstance(parents, list):
        return None  # parents 非列表（篡改痕迹）判损坏，不在此处抛 TypeError
    parents = [str(p) for p in parents]
    if any(not re.fullmatch(r"H\d+", p) for p in parents):
        return None
    if hop_id in parents:  # 自环 parent = 篡改痕迹，判损坏（F11 #6）
        return None
    if not isinstance(header.get("title", ""), str):
        return None
    artifacts = header.get("artifacts")
    if not isinstance(artifacts, list) or any(
        not isinstance(a, dict) for a in artifacts
    ):
        return None
    _normalize_merkle_extension_header(header)
    return LoadedHop(hop=hop, sha=hashlib.sha256(raw).hexdigest(), path=path)


def _reachable_hops(store: StoreContext, head_hop: str) -> dict[str, LoadedHop] | None:
    """head 起沿全部 parents 递归可达集；任一缺失/非法 → None。"""
    out: dict[str, LoadedHop] = {}
    stack = [str(head_hop)]
    while stack:
        hop_id = stack.pop()
        if hop_id in out:
            continue
        loaded = _load_hop(store, hop_id)
        if loaded is None:
            return None
        out[hop_id] = loaded
        for parent in loaded.hop.header.get("parents") or []:
            stack.append(str(parent))
    return out


def _walk_origin_chain(
    store: StoreContext, head_hop: str, topic_id: str
) -> tuple[list[LoadedHop] | None, str | None, str | None]:
    """首父回溯至 topic_origin 边界的 own 链（时间正序）。

    返回 (chain, missing_blocker, invalid_blocker)：
    - chain 完整合法 → (list, None, None)；
    - 阻断于缺失文件 → (None, hop_id, None)；
    - 阻断于存在但非法的文件 → (None, None, hop_id)。
    """
    chain_rev: list[LoadedHop] = []
    seen: set[str] = set()
    cur: str | None = str(head_hop)
    loaded: LoadedHop | None = None
    while cur is not None:
        if cur in seen:
            return None, None, cur
        seen.add(cur)
        if loaded is None:
            loaded = _load_hop(store, cur)
            if loaded is None:
                path = store.hops_dir / hop_file_name(cur)
                return None, (None if path.is_file() else cur), (cur if path.is_file() else None)
        if loaded.hop.header.get("topic_origin") != topic_id:
            return None, None, cur
        chain_rev.append(loaded)
        parents = [str(p) for p in (loaded.hop.header.get("parents") or [])]
        nxt = parents[0] if parents else None
        if nxt is None:
            break
        parent_loaded = _load_hop(store, nxt)
        if parent_loaded is None:
            path = store.hops_dir / hop_file_name(nxt)
            return None, (None if path.is_file() else nxt), (nxt if path.is_file() else None)
        if parent_loaded.hop.header.get("topic_origin") != topic_id:
            break  # 边界：fork 基点在链外
        cur = nxt
        loaded = parent_loaded
    chain_rev.reverse()
    return chain_rev, None, None


def _origin_chain_from_reachable(
    reachable: dict[str, LoadedHop], head_hop: str, topic_id: str
) -> list[LoadedHop] | None:
    """从可达集内取 own 链（时间正序）；用于冷重建/纳管的行构建路径。"""
    chain_rev: list[LoadedHop] = []
    seen: set[str] = set()
    cur: str | None = str(head_hop)
    while cur is not None:
        if cur in seen:
            return None
        seen.add(cur)
        loaded = reachable.get(cur)
        if loaded is None or loaded.hop.header.get("topic_origin") != topic_id:
            return None
        chain_rev.append(loaded)
        parents = [str(p) for p in (loaded.hop.header.get("parents") or [])]
        nxt = parents[0] if parents else None
        if nxt is not None:
            parent_loaded = reachable.get(nxt)
            if parent_loaded is None or parent_loaded.hop.header.get("topic_origin") != topic_id:
                nxt = None
        cur = nxt
    chain_rev.reverse()
    return chain_rev


def _record_block_rows(topic_id: str, hop_id: str, block: HopBlock, rep: ReplayedChain) -> None:
    """按块累积 item_hops / item_links 派生行与条目演进记录。"""
    records = rep.records.setdefault(block.item_id, [])
    records.append(hop_id)
    rep.item_hops_rows.append((topic_id, block.item_id, hop_id, block.op, len(records)))
    op = block.op
    creates = op in ("create", "inherit", "overturn", "fold") or (
        op == "resolve" and block.item_id != block.from_items[0]
    )
    if creates:
        rep.create_hops.setdefault(block.item_id, hop_id)
    if op == "inherit":
        parsed = _parse_origin(block.origin)
        if parsed is not None:
            src_topic, src_item, origin_hop = parsed
            rep.item_links_rows.append(
                (topic_id, block.item_id, hop_id, "inherit", src_topic, src_item, origin_hop)
            )
    elif op == "overturn":
        src_item = block.from_items[0] if block.from_items else ""
        parsed = _parse_origin(block.origin)
        src_topic = parsed[0] if parsed else topic_id
        origin_hop = parsed[2] if parsed else rep.create_hops.get(src_item, "")
        rep.item_links_rows.append(
            (topic_id, block.item_id, hop_id, "overturn", src_topic, src_item, origin_hop)
        )
        rep.overturns[block.item_id] = (origin_hop, hop_id)
    elif op == "resolve" and block.item_id != block.from_items[0]:
        src_item = block.from_items[0]
        parsed = _parse_origin(block.origin)
        src_topic = parsed[0] if parsed else topic_id
        origin_hop = parsed[2] if parsed else rep.create_hops.get(src_item, "")
        rep.item_links_rows.append(
            (topic_id, block.item_id, hop_id, "resolve", src_topic, src_item, origin_hop)
        )
    elif op == "fold":
        for src_item in block.from_items:
            rep.item_links_rows.append(
                (
                    topic_id,
                    block.item_id,
                    hop_id,
                    "fold",
                    topic_id,
                    src_item,
                    rep.create_hops.get(src_item, ""),
                )
            )


def _replay_chain(topic_id: str, chain: list[LoadedHop]) -> ReplayedChain:
    """own 链 → TopicDoc + 派生行（正反两路共用 apply_hop_block/apply_hop 内核）。"""
    doc = TopicDoc(topic_id=topic_id)
    rep = ReplayedChain(doc=doc, hops=[loaded.hop for loaded in chain])
    for loaded in chain:
        header = loaded.hop.header
        hop_id = str(header.get("hop_id", ""))
        ctx = ApplyContext(hop_id=hop_id, new_seq=dict(doc.next_seq))
        for block in loaded.hop.blocks:
            apply_hop_block(doc, block, ctx)
            _record_block_rows(topic_id, hop_id, block, rep)
        doc.next_seq = dict(ctx.new_seq)
        apply_hop(doc, header, [])  # 头部级字段唯一内核（D-P22）
    return rep


def _apply_next_seq_floor(doc: TopicDoc, floor: dict | None) -> None:
    """重放 next_seq 与既有高水位逐轨取 max（design §2.3 单调编号防重用不变量）。"""
    if not floor:
        return
    for track, value in floor.items():
        try:
            value = int(value)
        except (TypeError, ValueError):
            continue
        current = int(doc.next_seq.get(track, 0) or 0)
        doc.next_seq[track] = max(current, value)


def _render_replayed_text(
    rep: ReplayedChain, head_sha: str, next_seq_floor: dict | None = None
) -> str:
    """重放产物 → 标准 md 全文（含行尾短标与 `## 4.` 的 head sha12）。

    next_seq_floor：既有 md frontmatter / DB topics 行的高水位，逐轨取 max 后
    再渲染——修复/校准/纳管绝不回退条目编号。
    """
    _apply_next_seq_floor(rep.doc, next_seq_floor)
    if rep.doc.latest is not None:
        rep.doc.latest.sha12 = head_sha[:12]
    tags: dict[str, str] = {}
    for item_id, records in rep.records.items():
        tags[item_id] = format_trace_tag(records)
    for item_id, (origin_hop, overturn_hop) in rep.overturns.items():
        tags[item_id] = format_trace_tag(records=None, origin_hop=origin_hop, overturn_hop=overturn_hop)
    return render_topic_md(rep.doc, tags)


# ---------- 行写入辅助 ----------

def _upsert_hops_rows(conn: sqlite3.Connection, reachable: dict[str, LoadedHop]) -> None:
    """可达集内「尚未登记」的 hop 建行 + 全部 parent 边（ref_count 随后统一重算）。

    已登记行保持原 md_sha256 不动——纳管追平不得洗白祖先的既有登记，
    失配判定留给 ⑤；边用 INSERT OR IGNORE 幂等补齐。
    """
    for hop_id, loaded in reachable.items():
        if conn.execute("SELECT 1 FROM hops WHERE hop_id=?", (hop_id,)).fetchone() is not None:
            continue
        header = loaded.hop.header
        conn.execute(
            "INSERT OR REPLACE INTO hops(hop_id, topic_origin, session_id, created_at,"
            " actor, summary, next_focus, ref_count, md_sha256) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                hop_id,
                str(header.get("topic_origin", "")),
                str(header.get("session_id", "")),
                str(header.get("created_at", "")),
                str(header.get("actor", "")),
                str(header.get("summary", "")),
                str(header.get("next_focus", "")),
                0,
                loaded.sha,
            ),
        )
        for parent in header.get("parents") or []:
            conn.execute(
                "INSERT OR IGNORE INTO hop_edges(parent_hop, child_hop) VALUES(?,?)",
                (str(parent), hop_id),
            )


def _insert_replayed_rows(conn: sqlite3.Connection, rep: ReplayedChain, replace: bool) -> None:
    """写入重放派生行；replace=True 时先删同主题 own 链既有行（幂等重放）。"""
    topic_id = rep.doc.topic_id
    own_hops = [str(h.header.get("hop_id", "")) for h in rep.hops]
    if replace and own_hops:
        marks = ",".join("?" * len(own_hops))
        conn.execute(
            f"DELETE FROM item_hops WHERE topic_id=? AND hop_id IN ({marks})",
            [topic_id, *own_hops],
        )
        conn.execute(
            f"DELETE FROM item_links WHERE topic_id=? AND hop_id IN ({marks})",
            [topic_id, *own_hops],
        )
    conn.executemany(
        "INSERT OR REPLACE INTO item_hops(topic_id, item_id, hop_id, op, seq_order)"
        " VALUES(?,?,?,?,?)",
        rep.item_hops_rows,
    )
    conn.executemany(
        "INSERT OR REPLACE INTO item_links(topic_id, item_id, hop_id, link_type,"
        " src_topic_id, src_item_id, origin_hop) VALUES(?,?,?,?,?,?,?)",
        rep.item_links_rows,
    )


def _upsert_topic_row(
    conn: sqlite3.Connection, store: StoreContext, rep: ReplayedChain, md_sha: str
) -> None:
    doc = rep.doc
    head_header = rep.hops[-1].header if rep.hops else {}
    conn.execute(
        "INSERT OR REPLACE INTO topics(topic_id, title, head_hop, updated_at, last_actor,"
        " next_focus, next_seq_json, md_sha256) VALUES(?,?,?,?,?,?,?,?)",
        (
            doc.topic_id,
            doc.title,
            doc.head_hop,
            doc.updated_at or str(head_header.get("created_at", "")),
            doc.last_actor,
            str(head_header.get("next_focus", "")),
            json.dumps(doc.next_seq, ensure_ascii=False, sort_keys=True),
            md_sha,
        ),
    )
    refresh_match_index(conn, doc.topic_id, doc, md_sha)
    rewrite_topic_knowledge_refs(conn, doc.topic_id, head_header)


def _merged_src_heads(
    reachable: dict[str, LoadedHop], head_hop: str
) -> list[str]:
    """合流 src 头：head 为多父合流跳时，parents[1:] 中 origin != 本主题的父。

    单父（fork 首跳/普通推进）绝不是合流——防止 fork 崩溃窗口纳管时误删源主题。
    """
    loaded = reachable.get(str(head_hop))
    if loaded is None:
        return []
    parents = [str(p) for p in (loaded.hop.header.get("parents") or [])]
    if len(parents) < 2:
        return []
    own = str(loaded.hop.header.get("topic_origin", ""))
    out = []
    for parent in parents[1:]:
        parent_loaded = reachable.get(parent)
        if parent_loaded is not None and parent_loaded.hop.header.get("topic_origin") != own:
            out.append(parent)
    return out


def _origins_in_reachable(reachable: dict[str, LoadedHop]) -> set[str]:
    """可达集中出现的全部 topic_origin（含已并流 src）。"""
    return {
        str(loaded.hop.header.get("topic_origin", "")) for loaded in reachable.values()
    }


# ---------- ⑦ 冷重建 ----------

def _preserve_undo_stack(store: StoreContext, target_conn: sqlite3.Connection) -> None:
    """冷重建保留既有 undo 栈行（撤回计划只存在于 DB——重建不得清空
    LIMIT 3 剩余栈，否则 undo 一次后多步回滚全部丢失）；旧库损坏/缺失 → 空。"""
    if not store.db_path.is_file():
        return
    try:
        source = sqlite3.connect(str(store.db_path))
        source.row_factory = sqlite3.Row
    except sqlite3.Error:
        return
    try:
        for row in source.execute(
            "SELECT created_at, op_type, summary, payload_json FROM undo_stack"
            " ORDER BY undo_id"
        ).fetchall():
            target_conn.execute(
                "INSERT INTO undo_stack(created_at, op_type, summary, payload_json)"
                " VALUES(?,?,?,?)",
                (row["created_at"], row["op_type"], row["summary"], row["payload_json"]),
            )
    except sqlite3.DatabaseError:
        pass
    finally:
        source.close()


_KNOWLEDGE_FILE_RE = re.compile(r"^([a-z0-9][a-z0-9-]{0,63})\.md$")


def _tombstone_covers_knowledge(entry: dict, doc: KnowledgeDoc) -> bool:
    """Delete-Wins 判据：头 OID 命中 covered_oids 或代数 <= max_rev_seq。"""
    covered = entry.get("covered_oids")
    if isinstance(covered, list):
        if str(doc.head_rev_oid) in {str(oid) for oid in covered}:
            return True
    try:
        max_rev_seq = int(entry.get("max_rev_seq", 0) or 0)
    except (TypeError, ValueError):
        max_rev_seq = 0
    try:
        rev_seq = int(doc.rev_seq)
    except (TypeError, ValueError):
        rev_seq = 1
    return rev_seq <= max_rev_seq


# ---------- Knowledge 单通 scandir 快筛（design §3.5.2，QS-K3） ----------


@dataclass
class ScannedKnowledgeFile:
    name: str
    path: Path
    slug: str | None
    mtime_ns: int
    size: int


@dataclass
class KnowledgeScan:
    """单次 `os.scandir` 产物：未改文件集 + 解析缓存 + 步骤间已处置路径。"""

    md_files: list[ScannedKnowledgeFile] = field(default_factory=list)
    tmp_paths: list[Path] = field(default_factory=list)
    unchanged_slugs: set[str] = field(default_factory=set)
    claimed_paths: set[Path] = field(default_factory=set)
    parsed: dict[Path, KnowledgeDoc | None] = field(default_factory=dict)
    shas: dict[Path, str] = field(default_factory=dict)
    available: bool = True

    def version_candidate_paths(self) -> list[Path]:
        if not self.available:
            return []
        return [
            item.path
            for item in self.md_files
            if item.slug is None or item.slug not in self.unchanged_slugs
        ]


def _build_knowledge_scan(store: StoreContext, conn: sqlite3.Connection) -> KnowledgeScan:
    """对 `knowledge/` 执行唯一一次 `os.scandir`，按 `(mtime_ns, size)` 快筛。

    目录不存在视作空集；`knowledge_docs` 尚不存在（旧库）时按无行处理。
    """
    scan = KnowledgeScan()
    try:
        rows = conn.execute(
            "SELECT k_slug, md_mtime_ns, md_size FROM knowledge_docs"
        ).fetchall()
    except sqlite3.DatabaseError:
        rows = []
    by_slug = {str(row["k_slug"]): row for row in rows}
    try:
        entries = list(os.scandir(store.knowledge_dir))
    except FileNotFoundError:
        return scan  # 目录不存在：明确视作空集
    except OSError:
        scan.available = False  # 权限/IO 故障：不可据此删活跃行
        return scan
    for entry in entries:
        try:
            if not entry.is_file(follow_symlinks=False):
                continue
            stat = entry.stat(follow_symlinks=False)
        except OSError:
            scan.available = False
            continue
        name = entry.name
        path = Path(entry.path)
        if name.endswith(".tmp"):
            scan.tmp_paths.append(path)
            continue
        if not name.endswith(".md"):
            continue
        match = _KNOWLEDGE_FILE_RE.match(name)
        slug = match.group(1) if match else None
        scan.md_files.append(
            ScannedKnowledgeFile(
                name=name,
                path=path,
                slug=slug,
                mtime_ns=stat.st_mtime_ns,
                size=stat.st_size,
            )
        )
        row = by_slug.get(slug) if slug is not None else None
        if (
            row is not None
            and int(row["md_mtime_ns"] or 0) == stat.st_mtime_ns
            and int(row["md_size"] or 0) == stat.st_size
        ):
            scan.unchanged_slugs.add(slug)
    scan.md_files.sort(key=lambda item: item.name)
    return scan


def _read_knowledge_md_text(path: Path) -> tuple[str, str]:
    """单次读盘：UTF-8 文本（统一换行）+ 原始字节 SHA-256。"""
    raw = Path(path).read_bytes()
    text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    return text, hashlib.sha256(raw).hexdigest()


def _knowledge_path_exists(path: Path) -> bool | None:
    """存在性三态：True/False；权限或其它 OSError → None（不可据此判缺失）。"""
    try:
        Path(path).stat()
    except FileNotFoundError:
        return False
    except OSError:
        return None
    return True


def _scan_parse_knowledge(
    scan: KnowledgeScan, item: ScannedKnowledgeFile
) -> KnowledgeDoc | None:
    """按需求解析扫描项并缓存；语法/身份/版本不合法 → None（交步骤①隔离）。"""
    if item.path in scan.parsed:
        return scan.parsed[item.path]
    try:
        text, sha = _read_knowledge_md_text(item.path)
    except (OSError, UnicodeDecodeError):
        scan.parsed[item.path] = None
        return None
    scan.shas[item.path] = sha
    try:
        doc = parse_knowledge_md(text)
        if doc.k_slug != item.slug:
            doc = None
        elif int(doc.schema_version) > SUPPORTED_SCHEMA_VERSION:
            doc = None
    except (TypeError, ValueError):
        doc = None
    scan.parsed[item.path] = doc
    return doc


def _knowledge_self_consistent(doc: KnowledgeDoc) -> bool:
    try:
        return compute_krev_oid(doc) == doc.head_rev_oid
    except ValueError:
        return False


def _json_list(value) -> list[str]:
    if not isinstance(value, str):
        return []
    try:
        parsed = json.loads(value)
    except ValueError:
        return []
    return [str(item) for item in parsed] if isinstance(parsed, list) else []


def _json_dict(value) -> dict:
    if not isinstance(value, str):
        return {}
    try:
        parsed = json.loads(value)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _quarantine_knowledge(
    store: StoreContext,
    path: Path,
    suffix: str,
    reports: list[dict],
    reason: str,
    report_name: str = "knowledge_quarantined",
) -> Path | None:
    """把损坏/野生 md 改名为 `<stem>-<suffix>.md.corrupt` 并幂等补齐 .gitignore。"""
    store.ensure_gitignore()
    path = Path(path)
    suffix = suffix or "corrupt"
    base = f"{path.stem}-{suffix}"
    target = path.with_name(base + path.suffix + ".corrupt")
    counter = 1
    while target.exists():
        target = path.with_name(f"{base}-{counter}{path.suffix}.corrupt")
        counter += 1
    try:
        path.rename(target)
    except OSError as exc:
        reports.append(
            {
                "name": report_name,
                "status": "error",
                "detail": f"{path.name}: {exc}",
            }
        )
        return None
    reports.append(
        {
            "name": report_name,
            "status": "quarantined",
            "detail": f"{path.name} -> {target.name}（{reason}）",
        }
    )
    return target


def _knowledge_text_sha(path: Path) -> str | None:
    """文本口径哈希：与 `plan_k_cascade` 的 `read_text` 同源（CRLF 统一归一）。"""
    try:
        return sha256_text(
            Path(path).read_text(encoding="utf-8", errors="surrogateescape")
        )
    except (OSError, UnicodeError):
        return None


def _knowledge_delete_residue(
    conn: sqlite3.Connection, doc: KnowledgeDoc, item: ScannedKnowledgeFile
) -> bool:
    """undo_stack 存活 `k_delete` 记录命中（uid + pre_files 文本哈希）→ 待补删。

    比较口径统一为 `read_text` 归一化后的文本哈希：`pre_files` 由
    `plan_k_cascade` 以同一口径保存，因此 CRLF 文件不会误判为“新建知识”。
    """
    disk_text_sha = _knowledge_text_sha(item.path)
    if disk_text_sha is None:
        return False
    for row in conn.execute(
        "SELECT op_type, payload_json FROM undo_stack ORDER BY undo_id DESC"
    ).fetchall():
        if "k_delete" not in str(row["op_type"]):
            continue
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        deleted_uids = payload.get("deleted_uids")
        if not isinstance(deleted_uids, list):
            continue
        if str(doc.k_uid) not in {str(uid) for uid in deleted_uids}:
            continue
        pre_files = payload.get("pre_files")
        if not isinstance(pre_files, dict):
            continue
        for path_text, content in pre_files.items():
            if Path(str(path_text)).name != item.name or not isinstance(content, str):
                continue
            try:
                content_sha = sha256_text(content)
            except UnicodeError:
                continue
            if content_sha == disk_text_sha:
                return True
    return False


def _knowledge_doc_from_krev(
    path: Path, row: sqlite3.Row, conn: sqlite3.Connection
) -> KnowledgeDoc | None:
    """由 krev 分片 + DB 行兜底重建 KnowledgeDoc（正文须含完整章节）。"""
    try:
        delta = parse_krev_md(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not delta.sections:
        return None
    header = delta.header
    base_rev_oid = str(header.get("base_rev_oid", "") or "")
    parent_oids = header.get("parent_oids")
    if not isinstance(parent_oids, list):
        parent_oids = [base_rev_oid] if base_rev_oid else []
    ancestor_oids = header.get("ancestor_oids")
    if not isinstance(ancestor_oids, list):
        ancestor_oids = _json_list(row["ancestor_oids_json"])
    absorbed_uids = header.get("absorbed_uids")
    if not isinstance(absorbed_uids, list):
        absorbed_uids = []
    sec_last_rev = header.get("sec_last_rev")
    if not isinstance(sec_last_rev, dict):
        sec_last_rev = _json_dict(row["sec_last_rev_json"])
    relations = header.get("relations")
    if not isinstance(relations, list):
        relations = [
            {
                "type": str(edge["rel_type"]),
                "target_uid": str(edge["dst_k_uid"]),
                "target_slug": str(edge["dst_slug"]),
                "note": str(edge["note"]),
            }
            for edge in conn.execute(
                "SELECT rel_type, dst_k_uid, dst_slug, note FROM knowledge_edges"
                " WHERE src_k_uid=?",
                (str(row["k_uid"]),),
            ).fetchall()
        ]
    origin_topics = header.get("origin_topics")
    if not isinstance(origin_topics, list):
        try:
            origin_topics = json.loads(row["origin_topics_json"])
        except (TypeError, ValueError):
            origin_topics = []
        if not isinstance(origin_topics, list):
            origin_topics = []
    aliases = header.get("aliases")
    if not isinstance(aliases, list):
        aliases = _json_list(row["aliases_json"])
    try:
        schema_version = int(header.get("v", SUPPORTED_SCHEMA_VERSION))
    except (TypeError, ValueError):
        schema_version = SUPPORTED_SCHEMA_VERSION
    if schema_version > SUPPORTED_SCHEMA_VERSION:
        return None
    try:
        rev_seq = int(header.get("rev_seq", row["rev_seq"]))
    except (TypeError, ValueError):
        rev_seq = int(row["rev_seq"])
    return KnowledgeDoc(
        schema_version=schema_version,
        k_uid=str(header.get("k_uid", row["k_uid"])),
        k_slug=str(header.get("k_slug", row["k_slug"])),
        rev_seq=rev_seq,
        title=str(header.get("title", row["title"])),
        domain=str(header.get("domain", row["domain"])),
        aliases=[str(alias) for alias in aliases],
        summary=str(header.get("summary", row["summary"])),
        valid_for=str(header.get("valid_for", row["valid_for"])),
        head_rev_oid=str(header.get("head_rev_oid", row["head_rev_oid"])),
        parent_oids=[str(oid) for oid in parent_oids],
        ancestor_oids=[str(oid) for oid in ancestor_oids],
        absorbed_uids=[str(uid) for uid in absorbed_uids],
        sec_last_rev=sec_last_rev,
        updated_at=str(header.get("updated_at", row["updated_at"])),
        last_actor=str(header.get("last_actor", row["last_actor"])),
        last_model=str(
            header.get("last_model", header.get("model", row["last_model"]))
        ),
        relations=relations,
        origin_topics=origin_topics,
        sections=list(delta.sections),
    )


def _pending_knowledge_rollforward(
    pending: dict | None, row: sqlite3.Row, doc: KnowledgeDoc | None, disk_sha: str
) -> bool:
    """`.topicdock-amend-pending.json` 的 `k_entries` 是否命中该行的崩溃窗口。"""
    if not isinstance(pending, dict):
        return False
    entries = pending.get("k_entries")
    if isinstance(entries, dict):
        entries = list(entries.values())
    if not isinstance(entries, list):
        return False
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("k_uid", "")) not in ("", str(row["k_uid"])):
            continue
        if str(entry.get("k_slug", "")) not in ("", str(row["k_slug"])):
            continue
        if str(entry.get("old_rev_oid", "")) != str(row["head_rev_oid"]):
            continue
        expected = entry.get("expected_md_sha")
        if expected is None or str(expected) != disk_sha:
            continue
        if (
            doc is not None
            and "new_rev_oid" in entry
            and str(entry["new_rev_oid"]) != str(doc.head_rev_oid)
        ):
            continue
        return True
    return False


def _delete_knowledge_row(
    conn: sqlite3.Connection, store: StoreContext, k_uid: str
) -> None:
    """移除知识活跃索引（docs/FTS/出边/absorbed 目标行），保留 topic 绑定行。"""
    plan = plan_k_cascade(conn, store, [str(k_uid)])
    apply_k_cascade(conn, plan)


def _settle_absorbed_knowledge(
    conn: sqlite3.Connection, store: StoreContext, scan: KnowledgeScan
) -> tuple[list[dict], list[Path]]:
    """统一二次收口 `knowledge_absorbed`：纳管全部完成后清理仍存活的 src。

    不依赖扫描顺序：即使 dst 先被纳管、src 尚未入库，也在本轮末尾按当前 DB
    状态重算；情况 B（dst 已在库、仅 md 前进）同样收口。循环至稳定以覆盖
    多级吸收映射。
    """
    reports: list[dict] = []
    deferred: list[Path] = []
    for _ in range(16):
        targets = [
            str(row["target_k_uid"])
            for row in conn.execute(
                "SELECT DISTINCT target_k_uid FROM knowledge_absorbed"
            ).fetchall()
        ]
        deleted = False
        for dst_uid in targets:
            if conn.execute(
                "SELECT 1 FROM knowledge_docs WHERE k_uid=?", (dst_uid,)
            ).fetchone() is None:
                continue
            for row in conn.execute(
                "SELECT absorbed_uid FROM knowledge_absorbed WHERE target_k_uid=?",
                (dst_uid,),
            ).fetchall():
                uid = str(row["absorbed_uid"])
                if uid == dst_uid:
                    continue
                src = conn.execute(
                    "SELECT k_slug FROM knowledge_docs WHERE k_uid=?", (uid,)
                ).fetchone()
                if src is None:
                    continue
                plan = plan_k_cascade(conn, store, [uid])
                apply_k_cascade(conn, plan)
                for path_text in plan.md_paths:
                    path = Path(path_text)
                    scan.claimed_paths.add(path)
                    deferred.append(path)
                reports.append(
                    {
                        "name": "knowledge_merged_cleanup",
                        "status": "deleted",
                        "detail": str(src["k_slug"]),
                    }
                )
                deleted = True
        if not deleted:
            break
    return reports, deferred


def _adopt_crashed_knowledge(
    store: StoreContext,
    conn: sqlite3.Connection,
    scan: KnowledgeScan,
    ledger: dict[str, dict],
    ledger_corrupt: bool,
) -> tuple[list[dict], list[Path]]:
    """步骤 ③ 知识崩溃纳管：情况 A 四分支 / 情况 B 仅代数前进且祖先闭合。"""
    reports: list[dict] = []
    deferred: list[Path] = []
    if not scan.available:
        return reports, deferred
    db_by_uid = {
        str(row["k_uid"]): row
        for row in conn.execute(
            "SELECT k_uid, k_slug, rev_seq, head_rev_oid, ancestor_oids_json"
            " FROM knowledge_docs"
        ).fetchall()
    }
    for item in scan.md_files:
        if item.slug is None or item.slug in scan.unchanged_slugs:
            continue
        doc = _scan_parse_knowledge(scan, item)
        if doc is None or not _knowledge_self_consistent(doc):
            continue
        row = db_by_uid.get(str(doc.k_uid))
        if row is None:
            if ledger_corrupt:
                continue  # 台账损坏：冻结未入库文件（不纳管也不删除）
            entry = ledger.get(str(doc.k_uid))
            if isinstance(entry, dict) and _tombstone_covers_knowledge(entry, doc):
                scan.claimed_paths.add(item.path)
                if str(doc.head_rev_oid) == str(entry.get("last_rev_oid", "")):
                    deferred.append(item.path)
                    reports.append(
                        {
                            "name": "knowledge_tombstone_cleanup",
                            "status": "deleted",
                            "detail": item.name,
                        }
                    )
                else:
                    target = _quarantine_knowledge(
                        store,
                        item.path,
                        str(doc.k_uid)[:8],
                        reports,
                        "墓碑非同头并发分支",
                        report_name="blocked_by_tombstone",
                    )
                    if target is None:
                        scan.claimed_paths.discard(item.path)
                continue
            scan.claimed_paths.add(item.path)
            if _knowledge_delete_residue(conn, doc, item):
                deferred.append(item.path)
                reports.append(
                    {
                        "name": "knowledge_delete_cleanup",
                        "status": "deleted",
                        "detail": item.name,
                    }
                )
                continue
            upsert_knowledge_doc(
                conn,
                doc,
                scan.shas.get(item.path) or file_sha256(item.path),
                item.mtime_ns,
                item.size,
            )
            scan.unchanged_slugs.add(doc.k_slug)
            reports.append(
                {
                    "name": "knowledge_adopt",
                    "status": "repaired",
                    "detail": f"{doc.k_slug}@{str(doc.head_rev_oid)[3:9]}",
                }
            )
            continue
        try:
            doc_rev = int(doc.rev_seq)
            row_rev = int(row["rev_seq"])
        except (TypeError, ValueError):
            continue
        ancestors = {str(oid) for oid in doc.ancestor_oids}
        if doc_rev > row_rev and str(row["head_rev_oid"]) in ancestors:
            scan.claimed_paths.add(item.path)
            upsert_knowledge_doc(
                conn,
                doc,
                scan.shas.get(item.path) or file_sha256(item.path),
                item.mtime_ns,
                item.size,
            )
            scan.unchanged_slugs.add(doc.k_slug)
            reports.append(
                {
                    "name": "knowledge_adopt",
                    "status": "repaired",
                    "detail": f"{doc.k_slug}@{str(doc.head_rev_oid)[3:9]}",
                }
            )
    settle_reports, settle_files = _settle_absorbed_knowledge(conn, store, scan)
    reports.extend(settle_reports)
    deferred.extend(settle_files)
    return reports, deferred


def _repair_knowledge_mds(
    store: StoreContext,
    conn: sqlite3.Connection,
    scan: KnowledgeScan,
    protected: set | None = None,
) -> tuple[list[dict], list[Path]]:
    """步骤 ② 知识 md 修复：缺失/ sha 失配 → pending 追平 → krev 互备 → 自校验。"""
    reports: list[dict] = []
    deferred: list[Path] = []
    protected = protected or set()
    if not scan.available:
        return reports, deferred
    pending = _amend_pending(store)
    scan_by_slug = {
        item.slug: item for item in scan.md_files if item.slug is not None
    }
    rows = conn.execute(
        "SELECT k_uid, k_slug, rev_seq, head_rev_oid, md_sha256, aliases_json,"
        " summary, valid_for, ancestor_oids_json, sec_last_rev_json,"
        " origin_topics_json, updated_at, last_actor, last_model, title, domain"
        " FROM knowledge_docs"
    ).fetchall()
    for row in rows:
        k_uid = str(row["k_uid"])
        k_slug = str(row["k_slug"])
        if k_slug in scan.unchanged_slugs:
            continue
        md_path = store.knowledge_dir / f"{k_slug}.md"
        if md_path in protected:
            continue  # 未决 pending 日志声明的路径：全冻结，绝不改写/删除
        md_exists = _knowledge_path_exists(md_path)
        if md_exists is None:
            continue  # 权限/IO 故障：不可据此判缺失并删活跃行
        if not md_exists:
            krev_path = store.k_revs_dir / krev_file_name(str(row["head_rev_oid"]))
            krev_exists = _knowledge_path_exists(krev_path)
            if krev_exists is None:
                continue
            if krev_exists:
                doc = _knowledge_doc_from_krev(krev_path, row, conn)
                if (
                    doc is not None
                    and str(doc.k_uid) == k_uid
                    and _knowledge_self_consistent(doc)
                    and str(doc.head_rev_oid) == str(row["head_rev_oid"])
                ):
                    text = render_knowledge_md(doc)
                    atomic_write_text(md_path, text)
                    stat = md_path.stat()
                    upsert_knowledge_doc(
                        conn, doc, sha256_text(text), stat.st_mtime_ns, stat.st_size
                    )
                    reports.append(
                        {
                            "name": "knowledge_md_restored",
                            "status": "repaired",
                            "detail": k_slug,
                        }
                    )
                    continue
            _delete_knowledge_row(conn, store, k_uid)
            reports.append(
                {
                    "name": "knowledge_missing_cleaned",
                    "status": "deleted",
                    "detail": k_slug,
                }
            )
            continue

        item = scan_by_slug.get(k_slug)
        if item is not None and item.path == md_path:
            doc = _scan_parse_knowledge(scan, item)
            disk_sha = scan.shas.get(item.path)
            if not disk_sha:
                try:
                    disk_sha = file_sha256(md_path)
                except OSError:
                    continue
            mtime_ns, size = item.mtime_ns, item.size
        else:
            doc = None
            disk_sha = None
            try:
                text, disk_sha = _read_knowledge_md_text(md_path)
                doc = parse_knowledge_md(text)
                if int(doc.schema_version) > SUPPORTED_SCHEMA_VERSION:
                    doc = None
            except (OSError, UnicodeDecodeError, TypeError, ValueError):
                doc = None
            try:
                stat = md_path.stat()
                mtime_ns, size = stat.st_mtime_ns, stat.st_size
            except OSError:
                mtime_ns, size = 0, 0
        if not disk_sha or disk_sha == "MISSING":
            continue  # 读取失败/竞态：保留 DB 活跃行，交下一轮
        if disk_sha == str(row["md_sha256"]):
            conn.execute(
                "UPDATE knowledge_docs SET md_mtime_ns=?, md_size=? WHERE k_uid=?",
                (int(mtime_ns), int(size), k_uid),
            )
            continue

        if doc is not None and str(doc.k_uid) == k_uid and _pending_knowledge_rollforward(
            pending, row, doc, disk_sha
        ):
            upsert_knowledge_doc(conn, doc, disk_sha, mtime_ns, size)
            reports.append(
                {
                    "name": "knowledge_amend_rollforward",
                    "status": "repaired",
                    "detail": k_slug,
                }
            )
            continue

        krev_path = store.k_revs_dir / krev_file_name(str(row["head_rev_oid"]))
        krev_exists = _knowledge_path_exists(krev_path)
        if krev_exists is None:
            continue
        if krev_exists:
            restored = _knowledge_doc_from_krev(krev_path, row, conn)
            if (
                restored is not None
                and str(restored.k_uid) == k_uid
                and _knowledge_self_consistent(restored)
                and str(restored.head_rev_oid) == str(row["head_rev_oid"])
            ):
                text = render_knowledge_md(restored)
                atomic_write_text(md_path, text)
                stat = md_path.stat()
                upsert_knowledge_doc(
                    conn, restored, sha256_text(text), stat.st_mtime_ns, stat.st_size
                )
                reports.append(
                    {
                        "name": "knowledge_md_restored",
                        "status": "repaired",
                        "detail": k_slug,
                    }
                )
                continue

        if (
            doc is not None
            and str(doc.k_uid) == k_uid
            and _knowledge_self_consistent(doc)
        ):
            upsert_knowledge_doc(conn, doc, disk_sha, mtime_ns, size)
            reports.append(
                {
                    "name": "knowledge_md_repaired",
                    "status": "repaired",
                    "detail": k_slug,
                }
            )
            continue

        target = _quarantine_knowledge(
            store, md_path, k_uid[:8], reports, "sha 失配且自校验失败"
        )
        if target is None:
            continue  # 隔离失败：保留 DB 活跃行，下一轮重试；绝不静默删索引
        scan.claimed_paths.add(md_path)
        _delete_knowledge_row(conn, store, k_uid)
    return reports, deferred


def _krev_name_from_value(value) -> str | None:
    """把 OID / 路径统一折算为 `krev-<oid16>.md` 文件名。"""
    if not isinstance(value, str):
        return None
    if value.startswith("v1:") and len(value) >= 19:
        return krev_file_name(value)
    name = value.replace("\\", "/").rsplit("/", 1)[-1]
    if name.startswith("krev-") and name.endswith(".md"):
        return name
    return None


def _collect_krev_value_refs(value, refs: set[str]) -> None:
    if isinstance(value, str):
        name = _krev_name_from_value(value)
        if name is not None:
            refs.add(name)
    elif isinstance(value, dict):
        for child in value.values():
            _collect_krev_value_refs(child, refs)
    elif isinstance(value, (list, tuple)):
        for child in value:
            _collect_krev_value_refs(child, refs)


def _collect_krev_path_refs(value, refs: set[str]) -> None:
    if isinstance(value, dict):
        for path_text in value.keys():
            name = _krev_name_from_value(str(path_text))
            if name is not None:
                refs.add(name)
    elif isinstance(value, (list, tuple)):
        for path_text in value:
            name = _krev_name_from_value(path_text)
            if name is not None:
                refs.add(name)
    elif isinstance(value, str):
        name = _krev_name_from_value(value)
        if name is not None:
            refs.add(name)


def _collect_krev_refs(node, refs: set[str]) -> None:
    """递归收集 undo payload 中声明的 krev 引用（OID / `new_rev_oid` / 路径）。"""
    if isinstance(node, dict):
        for key, value in node.items():
            key_text = str(key).lower()
            if "krev" in key_text:
                _collect_krev_value_refs(value, refs)
            if key_text in ("pre_files", "created"):
                _collect_krev_path_refs(value, refs)
            if key_text == "k_entries":
                entries = (
                    value.values()
                    if isinstance(value, dict)
                    else value
                    if isinstance(value, (list, tuple))
                    else []
                )
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    for entry_key, entry_value in entry.items():
                        key_hint = str(entry_key).lower()
                        if "_rev_oid" in key_hint or (
                            isinstance(entry_value, str)
                            and entry_value.startswith("v1:")
                        ):
                            _collect_krev_value_refs(entry_value, refs)
            _collect_krev_refs(value, refs)
    elif isinstance(node, (list, tuple)):
        for item in node:
            _collect_krev_refs(item, refs)


def _compact_old_krevs(
    store: StoreContext, conn: sqlite3.Connection, scan: KnowledgeScan
) -> tuple[list[dict], list[Path]]:
    """步骤 ④：仅保留 undo_stack（LIMIT 3）引用的 krev；窗口外延后到提交后回收。"""
    reports: list[dict] = []
    deferred: list[Path] = []
    if not scan.available or not store.k_revs_dir.is_dir():
        return reports, deferred
    references: set[str] = set()
    for row in conn.execute(
        "SELECT payload_json FROM undo_stack ORDER BY undo_id DESC LIMIT 3"
    ).fetchall():
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict):
            _collect_krev_refs(payload, references)
    for path in sorted(store.k_revs_dir.glob("krev-*.md")):
        if path.name in references:
            continue
        deferred.append(path)
        reports.append(
            {"name": "krev_cleanup", "status": "deleted", "detail": path.name}
        )
    return reports, deferred


def _rebuild_knowledge_rows(
    conn: sqlite3.Connection,
    store: StoreContext,
    ledger: dict[str, dict],
    ledger_corrupt: bool,
    *,
    suppressed_k_uids: set | None = None,
    overlay_ledger: dict | None = None,
) -> tuple[int, int]:
    """冷重建纳管 `knowledge/*.md`；台账有效时过滤墓碑，损坏时正常纳管（N8a）。"""
    if not store.knowledge_dir.is_dir():
        return 0, 0
    suppressed = suppressed_k_uids or set()
    overlay = overlay_ledger or {}
    adopted = 0
    skipped = 0
    for md_path in sorted(store.knowledge_dir.glob("*.md")):
        match = _KNOWLEDGE_FILE_RE.match(md_path.name)
        if match is None:
            continue
        k_slug = match.group(1)
        try:
            doc = parse_knowledge_md(md_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            skipped += 1
            continue
        if doc.k_slug != k_slug:
            skipped += 1
            continue
        try:
            if int(doc.schema_version) > SUPPORTED_SCHEMA_VERSION:
                skipped += 1
                continue
        except (TypeError, ValueError):
            skipped += 1
            continue
        try:
            if compute_krev_oid(doc) != doc.head_rev_oid:
                skipped += 1
                continue
        except ValueError:
            skipped += 1
            continue
        if str(doc.k_uid) in suppressed:
            skipped += 1
            continue
        if (
            doc.k_uid in overlay
            and _tombstone_covers_knowledge(overlay[doc.k_uid], doc)
        ):
            skipped += 1
            continue
        if not ledger_corrupt and doc.k_uid in ledger:
            if _tombstone_covers_knowledge(ledger[doc.k_uid], doc):
                skipped += 1
                continue
        try:
            stat = md_path.stat()
        except OSError:
            skipped += 1
            continue
        upsert_knowledge_doc(
            conn, doc, file_sha256(md_path), stat.st_mtime_ns, stat.st_size
        )
        adopted += 1
    return adopted, skipped


def _rebuild_knowledge_tombstones(
    conn: sqlite3.Connection,
    ledger: dict[str, dict],
    ledger_corrupt: bool,
) -> int:
    """有效墓碑台账逐项派生 `knowledge_tombstones`；损坏台账按 N8a 跳过。"""
    if ledger_corrupt:
        return 0
    rows = []
    for uid, entry in ledger.items():
        row = _tombstone_row_tuple(uid, entry)
        rows.append(
            (
                row[0],
                row[1],
                row[2],
                row[3],
                row[4],
                row[5],
                json.dumps(list(row[6]), ensure_ascii=False),
                json.dumps(list(row[7]), ensure_ascii=False),
                row[8],
            )
        )
    conn.executemany(
        "INSERT OR REPLACE INTO knowledge_tombstones(uid, kind, slug, deleted_at,"
        " max_rev_seq, last_rev_oid, covered_oids_json, absorbed_uids_json,"
        " merged_into_uid) VALUES(?,?,?,?,?,?,?,?,?)",
        rows,
    )
    return len(rows)


def rebuild_db_from_markdown(
    store: StoreContext,
    *,
    _skip_pending: bool = False,
    _protected_paths: set | None = None,
) -> list[dict]:
    """`topicdock.db.tmp` 全表重建（D-P12/D-P23）：语法合法 + ID 一致 + 跳链完整的主题
    100% 入库；损坏/失配/链不完整主题跳过并清理其文件与孤立分片；重建后校准顶层短标。

    本函数独立完成「建 tmp 库 → 原子替换 → 文件清理」全过程，不依赖调用方事务。
    `_skip_pending=False` 且存在 pending 日志时先按 D6 同套逻辑尝试收敛；仍卡住则
    保留日志并按 op/台账合成覆盖抑制集（被抑制的主题/知识不入库、文件进保护集）。
    """
    reports: list[dict] = []
    _raise_on_newer_schema(store)
    protected: set = set(_protected_paths or ())
    overlay = None
    source_detail = ""
    if not _skip_pending and (store.root / _TOMBSTONE_PENDING_NAME).is_file():
        outcome = _consume_tombstone_pending(store)
        if outcome["status"] == "converged":
            reports.append(
                {
                    "name": "tombstone_pending",
                    "status": "repaired",
                    "detail": outcome.get("detail", ""),
                }
            )
        elif (
            outcome.get("parse_ok")
            and outcome.get("schema_ok")
            and not outcome.get("read_error")
        ):
            # 合法 v2 但仍卡住：保留日志，按日志抑制集冷重建（overlay + protected）
            reports.append(
                {
                    "name": "tombstone_pending",
                    "status": "invalid",
                    "detail": outcome.get("detail", "存在卡住的 pending 日志"),
                }
            )
            overlay = _pending_suppression_overlay(store)
        else:
            # A-strict：非合法 v2（语法损坏 / schema 非法 / 读取异常）一律失败关闭
            raise InvalidInput(
                "墓碑 pending 日志非法（A-strict 失败关闭，0 字节写盘，日志保留）："
                "请先运行 td doctor --pending status 检视，再运行 "
                "td doctor --pending abort --yes 归档解冻后重跑 td doctor --rebuild"
            )
    tombstone_ledger, ledger_corrupt = read_tombstones_ledger(store)
    suppressed_k: set = set()
    suppressed_topics: set = set()
    effective_ledger = dict(tombstone_ledger)
    if overlay is not None:
        suppressed_k = overlay["suppressed_k_uids"]
        suppressed_topics = overlay["suppressed_topic_ids"]
        for uid, entry in overlay["overlay_ledger"].items():
            effective_ledger[uid] = _merge_tombstone_entry(
                effective_ledger.get(uid), entry
            )
        # journal 声明的全部路径（含不可达 dead_hops）一律进保护集
        for rel in overlay.get("declared_paths", ()):
            protected.add(_pending_join(store, rel))
        source_detail = "（含 pending 日志抑制集）"
    tmp_path = store.db_path.with_name(store.db_path.name + ".tmp")
    for suffix in ("", "-wal", "-shm"):
        try:
            (store.root / (tmp_path.name + suffix)).unlink()
        except FileNotFoundError:
            pass
    conn = sqlite3.connect(str(tmp_path))
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA_SQL)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', '1')")
    match_index_available = ensure_match_index(conn)
    knowledge_index_available = ensure_knowledge_index(conn)

    valid: list[dict] = []
    skipped: list[str] = []
    for md_path in sorted(store.topics_dir.glob("*.md")):
        match = _TOPIC_FILE_RE.match(md_path.name)
        if match is None:
            continue
        topic_id = match.group(1)
        if topic_id in suppressed_topics:
            # R3-04：先于解析与跳链校验检查日志抑制；文件保留、不入 valid/skipped
            protected.add(md_path)
            # 尽力保护其可达 hop（解析失败不影响抑制决定，也不入 skipped）
            try:
                doc = parse_topic_md(md_path.read_text(encoding="utf-8"))
                reachable = (
                    _reachable_hops(store, doc.head_hop) if doc.head_hop else None
                )
            except (OSError, ValueError):
                reachable = None
            for hop_id in reachable or {}:
                protected.add(store.hops_dir / hop_file_name(str(hop_id)))
            continue
        try:
            doc = parse_topic_md(md_path.read_text(encoding="utf-8"))
            if doc.topic_id != topic_id or not doc.head_hop:
                skipped.append(topic_id)
                continue
            reachable = _reachable_hops(store, doc.head_hop)
            chain = (
                _origin_chain_from_reachable(reachable, doc.head_hop, topic_id)
                if reachable is not None
                else None
            )
            if reachable is None or chain is None:
                skipped.append(topic_id)
                continue
            head_loaded = reachable.get(str(doc.head_hop))
            head_oid = None
            if head_loaded is not None:
                try:
                    head_oid = compute_hop_oid(head_loaded.hop)
                except ValueError:
                    head_oid = None
            if _tombstone_blocks_topic(effective_ledger, head_oid):
                # Delete-Wins 抑制：不入 valid 亦不入 skipped，文件整体进保护集
                protected.add(md_path)
                for hop_id in reachable:
                    protected.add(
                        store.hops_dir / hop_file_name(str(hop_id))
                    )
                continue
            rep = _replay_chain(topic_id, chain)
            text = _render_replayed_text(rep, chain[-1].sha, doc.next_seq)
        except (OSError, ValueError):
            skipped.append(topic_id)
            continue
        valid.append(
            {"topic_id": topic_id, "reachable": reachable, "rep": rep, "text": text}
        )

    skipped = list(dict.fromkeys(skipped))
    all_reachable: dict[str, LoadedHop] = {}
    for entry in valid:
        all_reachable.update(entry["reachable"])
    _upsert_hops_rows(conn, all_reachable)

    built_origins: set[str] = set()
    for entry in valid:
        topic_id, rep, text = entry["topic_id"], entry["rep"], entry["text"]
        md_path = store.topics_dir / f"{topic_id}.md"
        if md_path.read_text(encoding="utf-8") != text:  # 校准漂移短标/篡改内容
            atomic_write_text(md_path, text)
        _insert_replayed_rows(conn, rep, replace=False)
        _upsert_topic_row(conn, store, rep, sha256_text(text))
        built_origins.add(topic_id)
        # 可达集内已并流 src（无存活 md）的派生行：item_hops/item_links 按 origin 建行（复审 #8）
        for origin in _origins_in_reachable(entry["reachable"]):
            if origin in built_origins:
                continue
            origin_hops = sorted(
                (
                    hop_id
                    for hop_id in all_reachable
                    if str(all_reachable[hop_id].hop.header.get("topic_origin", "")) == origin
                ),
                key=_hop_number,
            )
            try:
                rep_x = _replay_chain(origin, [all_reachable[h] for h in origin_hops])
            except ValueError:
                continue
            _insert_replayed_rows(conn, rep_x, replace=False)
            built_origins.add(origin)

    knowledge_adopted, knowledge_skipped = _rebuild_knowledge_rows(
        conn,
        store,
        tombstone_ledger,
        ledger_corrupt,
        suppressed_k_uids=suppressed_k,
        overlay_ledger=effective_ledger,
    )
    knowledge_tombstones = _rebuild_knowledge_tombstones(
        conn, tombstone_ledger, ledger_corrupt
    )
    refresh_ref_counts(conn, all_reachable.keys())
    _preserve_undo_stack(store, conn)
    number = next_hop_seq_value(store, conn)
    conn.execute(
        "INSERT INTO meta(key, value) VALUES('next_hop_seq', ?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(number),),
    )
    skipped = list(dict.fromkeys(skipped))
    if match_index_available:
        _write_match_index_meta(conn, _MATCH_INDEX_SCHEMA, {})
    if knowledge_index_available:
        _write_knowledge_index_meta(conn, _KNOWLEDGE_INDEX_SCHEMA, {})
    conn.commit()
    conn.close()
    os.replace(tmp_path, store.db_path)
    for suffix in ("-wal", "-shm"):
        try:
            (store.root / (store.db_path.name + suffix)).unlink()
        except FileNotFoundError:
            pass

    deferred: list[Path] = []
    for topic_id in skipped:
        md_path = store.topics_dir / f"{topic_id}.md"
        if md_path.is_file() and md_path not in protected:
            md_path.unlink()
            deferred.append(md_path)
    live_ids = set(all_reachable)
    for hop_path in sorted(store.hops_dir.glob("hop-*.md")):
        match = _HOP_FILE_RE.match(hop_path.name)
        if match is None:
            continue
        if hop_path in protected:
            continue
        if f"H{int(match.group(1)):03d}" not in live_ids:
            hop_path.unlink()
            deferred.append(hop_path)

    detail = (
        f"重建 {len(valid)} 个主题 / {len(all_reachable)} 个跳；"
        f"清理损坏主题 {len({t for t in skipped})} 个{source_detail}"
    )
    reports.append({"name": "rebuild_db", "status": "repaired", "detail": detail})
    if match_index_available:
        reports.append(
            {
                "name": "match_index",
                "status": "rebuilt",
                "detail": f"{_MATCH_INDEX_SCHEMA}，重建 {len(valid)} 个主题索引",
            }
        )
    else:
        reports.append(
            {
                "name": "match_index",
                "status": "unavailable",
                "detail": "SQLite 未启用 FTS5；匹配索引不可用",
            }
        )
    reports.append(
        {
            "name": "knowledge_rebuild",
            "status": "repaired",
            "detail": (
                f"纳管 {knowledge_adopted} 个知识包；跳过 {knowledge_skipped} 个；"
                f"墓碑 {knowledge_tombstones} 条"
            ),
        }
    )
    if knowledge_index_available:
        reports.append(
            {
                "name": "knowledge_index",
                "status": "rebuilt",
                "detail": f"{_KNOWLEDGE_INDEX_SCHEMA}，重建 {knowledge_adopted} 个知识索引",
            }
        )
    else:
        reports.append(
            {
                "name": "knowledge_index",
                "status": "unavailable",
                "detail": "SQLite 未启用 FTS5；知识索引不可用",
            }
        )
    if ledger_corrupt:
        reports.append(
            {
                "name": "tombstones_ledger",
                "status": "invalid",
                "detail": (
                    "墓碑台账损坏，冷重建已跳过墓碑过滤；"
                    "请修复或删除 tombstones/index.json 后重跑 doctor --rebuild"
                ),
            }
        )
    else:
        reports.append({"name": "tombstones_ledger", "status": "ok"})
    return reports


# ---------- 匹配索引一次性迁移（design §5.2） ----------

def _read_match_index_skipped(conn: sqlite3.Connection) -> dict[str, str]:
    row = conn.execute(
        "SELECT value FROM meta WHERE key=?", (_MATCH_INDEX_SKIPPED_KEY,)
    ).fetchone()
    if row is None:
        return {}
    try:
        data = json.loads(row["value"])
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(key): str(value) for key, value in data.items()}


def _write_match_index_meta(
    conn: sqlite3.Connection, schema: str, skipped: dict[str, str]
) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (_MATCH_INDEX_SCHEMA_KEY, schema),
    )
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (
            _MATCH_INDEX_SKIPPED_KEY,
            json.dumps(skipped, ensure_ascii=False, sort_keys=True),
        ),
    )


def _load_topic_doc_for_index(store: StoreContext, topic_id: str) -> TopicDoc | None:
    """迁移读顶层 md（`parse_topic_md`，O(1) 单文件；不强制 `_replay_chain`）。"""
    md_path = store.topics_dir / f"{topic_id}.md"
    try:
        doc = parse_topic_md(md_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnsupportedSchemaVersion):
        return None
    return doc if doc.topic_id == topic_id else None


def _migrate_match_index_once(
    store: StoreContext, conn: sqlite3.Connection
) -> dict | None:
    global _FTS_NEEDS_FULL_REINDEX
    row = conn.execute(
        "SELECT value FROM meta WHERE key=?", (_MATCH_INDEX_SCHEMA_KEY,)
    ).fetchone()
    current_schema = row["value"] if row is not None else None
    full = _FTS_NEEDS_FULL_REINDEX or current_schema != _MATCH_INDEX_SCHEMA
    topics = {
        row["topic_id"]: row["md_sha256"]
        for row in conn.execute("SELECT topic_id, md_sha256 FROM topics")
    }
    indexed = {
        row["topic_id"]: row["md_sha256"]
        for row in conn.execute("SELECT topic_id, md_sha256 FROM topic_fts")
    }
    if full:
        conn.execute("DROP TABLE IF EXISTS inverted_index")
        conn.execute("DELETE FROM topic_fts")
    stale = [topic_id for topic_id in indexed if topic_id not in topics]
    if stale:
        delete_match_index(conn, stale)
    # 重复行（手工写入/旧缺陷）按集合比较无法发现：强制重索引收敛为单行
    duplicated = {
        row["topic_id"]
        for row in conn.execute(
            "SELECT topic_id FROM topic_fts GROUP BY topic_id HAVING COUNT(*) > 1"
        )
    }
    skipped_previous = _read_match_index_skipped(conn)
    skipped: dict[str, str] = {}
    reindexed = 0
    for topic_id, md_sha in topics.items():
        # 已登记 skip 且 md 不变：不重试解析；若残留 FTS 行/重复行则清掉，登记保留。
        # 必须先于「索引一致」短路，否则同 sha 的残留行会先命中 continue。
        if not full and skipped_previous.get(topic_id) == md_sha:
            if topic_id in indexed or topic_id in duplicated:
                delete_match_index(conn, [topic_id])
            skipped[topic_id] = md_sha
            continue
        if not full and topic_id not in duplicated and indexed.get(topic_id) == md_sha:
            continue
        doc = _load_topic_doc_for_index(store, topic_id)
        if doc is None:
            if topic_id in indexed or topic_id in duplicated:
                delete_match_index(conn, [topic_id])
            skipped[topic_id] = md_sha
            continue
        refresh_match_index(conn, topic_id, doc, md_sha)
        reindexed += 1
    if full or current_schema != _MATCH_INDEX_SCHEMA or skipped != skipped_previous:
        _write_match_index_meta(conn, _MATCH_INDEX_SCHEMA, skipped)
    _FTS_NEEDS_FULL_REINDEX = False
    if skipped:
        return {
            "name": "match_index",
            "status": "mismatch",
            "detail": f"跳过 {len(skipped)} 个无法解析的主题: {', '.join(sorted(skipped))}",
        }
    if reindexed or stale or full:
        return {
            "name": "match_index",
            "status": "rebuilt",
            "detail": f"重建 {reindexed} 个主题索引",
        }
    return None


def _recover_match_index(
    store: StoreContext, conn: sqlite3.Connection, cause: BaseException
) -> dict:
    """FTS 损坏自愈：drop + 重建空表 + 全量重索引；最终失败降级为 unavailable。"""
    global _FTS5_AVAILABLE, _FTS_NEEDS_FULL_REINDEX
    try:
        conn.execute("SAVEPOINT match_index_recover")
    except sqlite3.DatabaseError:
        _FTS5_AVAILABLE = False
        return {
            "name": "match_index",
            "status": "unavailable",
            "detail": f"匹配索引损坏且无法重建（{cause}）；请运行 td doctor --rebuild",
        }
    try:
        _drop_match_index_table(conn)
        conn.execute(_TOPIC_FTS_SQL)
        conn.execute("SELECT COUNT(*), MIN(md_sha256) FROM topic_fts").fetchone()
        _FTS_NEEDS_FULL_REINDEX = True
        _migrate_match_index_once(store, conn)
    except (MatchIndexError, sqlite3.DatabaseError):
        try:
            conn.execute("ROLLBACK TO SAVEPOINT match_index_recover")
            conn.execute("RELEASE SAVEPOINT match_index_recover")
        except sqlite3.DatabaseError:
            pass
        _FTS5_AVAILABLE = False
        return {
            "name": "match_index",
            "status": "unavailable",
            "detail": f"匹配索引损坏且无法重建（{cause}）；请运行 td doctor --rebuild",
        }
    conn.execute("RELEASE SAVEPOINT match_index_recover")
    skipped = _read_match_index_skipped(conn)
    if skipped:
        return {
            "name": "match_index",
            "status": "mismatch",
            "detail": (
                "检测到索引损坏，已清理重建；"
                f"跳过 {len(skipped)} 个无法解析的主题: {', '.join(sorted(skipped))}"
            ),
        }
    return {
        "name": "match_index",
        "status": "rebuilt",
        "detail": "检测到索引损坏，已清理并全量重建",
    }


def migrate_match_index(
    store: StoreContext, conn: sqlite3.Connection
) -> dict | None:
    """一次性索引迁移（design §5.2）：`(topic_id, md_sha256)` 集合比较 + 损坏自愈。

    索引正常（零写入）时返回 None；实际重建/降级/跳过时返回 doctor 报告项。
    迁移在调用方事务内以 SAVEPOINT 保证原子，失败不污染七步自愈成果。
    """
    if _FTS5_AVAILABLE is False:
        return {
            "name": "match_index",
            "status": "unavailable",
            "detail": "SQLite 未启用 FTS5；匹配索引不可用",
        }
    try:
        conn.execute("SAVEPOINT match_index_migrate")
    except sqlite3.DatabaseError as exc:
        return _recover_match_index(store, conn, exc)
    try:
        report = _migrate_match_index_once(store, conn)
    except (MatchIndexError, sqlite3.DatabaseError) as exc:
        try:
            conn.execute("ROLLBACK TO SAVEPOINT match_index_migrate")
            conn.execute("RELEASE SAVEPOINT match_index_migrate")
        except sqlite3.DatabaseError:
            pass
        return _recover_match_index(store, conn, exc)
    conn.execute("RELEASE SAVEPOINT match_index_migrate")
    return report


# ---------- ⑥ meta.json 水位线修复 ----------

def _repair_meta_json(store: StoreContext, conn: sqlite3.Connection) -> dict:
    """meta.json 的 max_hop_seq 三源取 max（meta 自身 / hop 文件 / topics.head）。"""
    meta = store.meta_json()
    try:
        current = int(meta.get("max_hop_seq", 0) or 0)
    except (TypeError, ValueError):
        current = 0
    max_file = 0
    for path in store.hops_dir.glob("hop-*.md"):
        match = _HOP_FILE_RE.match(path.name)
        if match:
            max_file = max(max_file, int(match.group(1)))
    max_head = 0
    for row in conn.execute("SELECT head_hop FROM topics"):
        number = _hop_number(row["head_hop"])
        if number > 0:
            max_head = max(max_head, number)
    correct = max(current, max_file, max_head)
    if meta.get("schema_version") is None or meta.get("max_hop_seq") != correct:
        meta.setdefault("schema_version", 1)
        meta["max_hop_seq"] = correct
        store.write_meta(meta)
        return {"name": "meta_json", "status": "repaired", "detail": f"max_hop_seq={correct}"}
    return {"name": "meta_json", "status": "ok"}


# ---------- ③ 崩溃追平/纳管 ----------

def _adopt_crashed_topics(store: StoreContext, conn: sqlite3.Connection) -> tuple[list[dict], list[Path]]:
    """磁盘 md 合法、DB 无主题或 head 落后、live_refs(head)==0 的崩溃窗口 → 重放纳管。

    合流提交序 ②③ 窗口（dst md 已写、DB 未提交）：纳管 dst 时发现合流 parents 含
    存活 src 的 head → 补删 src 行 + src.md（undo 无条目为已接受损失，复审 #6）。
    """
    reports: list[dict] = []
    deferred: list[Path] = []
    db_heads = {
        row["topic_id"]: row["head_hop"]
        for row in conn.execute("SELECT topic_id, head_hop FROM topics")
    }
    for md_path in sorted(store.topics_dir.glob("*.md")):
        match = _TOPIC_FILE_RE.match(md_path.name)
        if match is None:
            continue
        topic_id = match.group(1)
        try:
            doc = parse_topic_md(md_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if doc.topic_id != topic_id or not doc.head_hop:
            continue
        head = str(doc.head_hop)
        if topic_id in db_heads and _hop_number(db_heads[topic_id]) >= _hop_number(head):
            continue
        loaded_head = _load_hop(store, head)
        if loaded_head is None or loaded_head.hop.header.get("topic_origin") != topic_id:
            continue
        if live_refs(conn, head) != 0:
            continue  # src after being merged by confluence: goes to ① wild cleanup, never mistakenly adopted (D-P21)
        reachable = _reachable_hops(store, head)
        chain = _origin_chain_from_reachable(reachable, head, topic_id) if reachable else None
        if reachable is None or chain is None:
            continue
        try:
            rep = _replay_chain(topic_id, chain)
        except ValueError:
            continue
        if (
            md_path.read_text(encoding="utf-8")
            != _render_replayed_text(rep, chain[-1].sha, doc.next_seq)
        ):
            continue  # md inconsistent with replay = tampering rather than crash window → ① cleanup
        _upsert_hops_rows(conn, reachable)
        _insert_replayed_rows(conn, rep, replace=True)
        _upsert_topic_row(
            conn, store, rep, sha256_text(md_path.read_text(encoding="utf-8"))
        )
        refresh_ref_counts(conn, reachable.keys())
        for src_head in _merged_src_heads(reachable, head):
            src_loaded = reachable.get(src_head)
            if src_loaded is None:
                continue
            src_origin = str(src_loaded.hop.header.get("topic_origin", ""))
            src_row = conn.execute(
                "SELECT head_hop FROM topics WHERE topic_id=?", (src_origin,)
            ).fetchone()
            if src_row is None or src_row["head_hop"] != src_head:
                continue  # src has advanced or this is not its current head: not a ②③ confluence window, never mistakenly deleted
            conn.execute("DELETE FROM topics WHERE topic_id=?", (src_origin,))
            delete_topic_knowledge_refs(conn, [src_origin])
            delete_match_index(conn, [src_origin])
            src_md = store.topics_dir / f"{src_origin}.md"
            if src_md.is_file():
                deferred.append(src_md)
            refresh_ref_counts(conn, [src_head])
        db_heads[topic_id] = head
        reports.append(
            {"name": "adopt_crashed", "status": "repaired", "detail": f"{topic_id}@{head}"}
        )
    return reports, deferred


# ---------- ① 野生文件清理 ----------

def _cleanup_wild_files(
    store: StoreContext,
    conn: sqlite3.Connection,
    scan: KnowledgeScan | None = None,
    ledger_corrupt: bool = False,
) -> list[dict]:
    """五目录 `*.tmp` 清扫 + 篡改 ID topic md 删除 + 无 DB 归属 knowledge md 隔离。

    ③ 之后执行；知识野生/损坏文件只在墓碑台账有效时改名隔离（N2/N4）。
    """
    reports: list[dict] = []
    for directory in (
        store.topics_dir,
        store.hops_dir,
        store.k_revs_dir,
        store.tombstones_path.parent,
    ):
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.tmp")):
            path.unlink()
            reports.append(
                {"name": "tmp_sweep", "status": "deleted", "detail": str(path.name)}
            )
    if scan is not None:
        knowledge_tmp = list(scan.tmp_paths) if scan.available else []
    elif store.knowledge_dir.is_dir():
        knowledge_tmp = sorted(store.knowledge_dir.glob("*.tmp"))
    else:
        knowledge_tmp = []
    for path in knowledge_tmp:
        try:
            path.unlink()
        except OSError:
            continue
        reports.append(
            {"name": "tmp_sweep", "status": "deleted", "detail": str(path.name)}
        )

    db_ids = {row["topic_id"] for row in conn.execute("SELECT topic_id FROM topics")}
    for md_path in sorted(store.topics_dir.glob("*.md")):
        match = _TOPIC_FILE_RE.match(md_path.name)
        if match is None:
            continue  # 非 topic 命名（编辑器临时文件等）忽略
        topic_id = match.group(1)
        try:
            doc = parse_topic_md(md_path.read_text(encoding="utf-8"))
            tampered = doc.topic_id != topic_id
        except (OSError, ValueError, UnsupportedSchemaVersion):
            tampered = True  # frontmatter 不可读 ⇒ 无法验证 ID 一致性
        if tampered or topic_id not in db_ids:
            md_path.unlink()
            reports.append(
                {"name": "wild_cleanup", "status": "deleted", "detail": md_path.name}
            )

    if scan is None or ledger_corrupt or not scan.available:
        return reports
    db_uids = {
        str(row["k_uid"]) for row in conn.execute("SELECT k_uid FROM knowledge_docs")
    }
    db_slugs = {
        str(row["k_slug"]) for row in conn.execute("SELECT k_slug FROM knowledge_docs")
    }
    for item in scan.md_files:
        if item.path in scan.claimed_paths:
            continue
        if item.slug is not None and item.slug in scan.unchanged_slugs:
            continue
        doc = _scan_parse_knowledge(scan, item)
        sha8 = (scan.shas.get(item.path) or file_sha256(item.path))[:8]
        if doc is None:
            if item.slug is not None and item.slug in db_slugs:
                continue  # DB 归属但语法损坏：交步骤 ② 用 krev/自校验处置
            _quarantine_knowledge(
                store, item.path, sha8, reports, "无法解析"
            )
            continue
        if str(doc.k_uid) in db_uids and doc.k_slug == item.slug:
            continue  # 已登记：sha 失配交步骤 ②
        _quarantine_knowledge(
            store,
            item.path,
            str(doc.k_uid)[:8] or sha8,
            reports,
            "无 DB 归属/文件名失配/自校验失败",
        )
    return reports


# ---------- ② 顶层 md 修复 ----------

def _repair_topic_mds(
    store: StoreContext,
    conn: sqlite3.Connection,
    protected: set | None = None,
) -> tuple[list[dict], list[str]]:
    """DB 主题的 md 缺失/sha 不匹配 → 链完整则重放覆写修复（含 title/artifacts 快照还原，
    D-P33）；链不完整（含缺失 own 跳）则级联删除（D-P20：仅 md 亦坏时才级联）。"""
    reports: list[dict] = []
    cascade_ids: list[str] = []
    protected = protected or set()
    for row in conn.execute(
        "SELECT topic_id, head_hop, md_sha256, next_seq_json FROM topics"
    ).fetchall():
        topic_id, head = row["topic_id"], row["head_hop"]
        md_path = store.topics_dir / f"{topic_id}.md"
        if md_path in protected:
            continue  # 未决 pending 日志声明的路径：全冻结，绝不覆写/级联
        if file_sha256(md_path) == row["md_sha256"]:
            continue
        chain, missing, invalid = _walk_origin_chain(store, head, topic_id)
        if chain is None:
            cascade_ids.append(topic_id)
            continue
        try:
            floor = json.loads(row["next_seq_json"])
            if not isinstance(floor, dict):
                floor = {}
        except ValueError:
            floor = {}
        try:
            rep = _replay_chain(topic_id, chain)
            text = _render_replayed_text(rep, chain[-1].sha, floor)
        except ValueError:
            cascade_ids.append(topic_id)
            continue
        atomic_write_text(md_path, text)
        conn.execute(
            "UPDATE topics SET md_sha256=?, next_seq_json=? WHERE topic_id=?",
            (
                sha256_text(text),
                json.dumps(rep.doc.next_seq, ensure_ascii=False, sort_keys=True),
                topic_id,
            ),
        )
        refresh_match_index(conn, topic_id, rep.doc, sha256_text(text))
        reports.append(
            {"name": "md_repair", "status": "repaired", "detail": f"{topic_id}（重放还原）"}
        )
    return reports, cascade_ids


# ---------- ②b 存量过转义实体收敛（doctor 专属，不进入七步自愈序） ----------

def _item_lines_contain_entity(text: str) -> bool:
    """md 条目行是否含 `&#8212;` 字节（`&#40;` 不在扫描范围）。"""
    for line in text.split("\n"):
        if "&#8212;" not in line:
            continue
        if _A_LINE_RE.match(line) or _PLAIN_LINE_RE.match(line):
            return True
    return False


def _next_seq_floor(*floors) -> dict[str, int]:
    """逐轨取 max（md frontmatter 与 DB `next_seq_json` 的水位不变量）。"""
    merged: dict[str, int] = {}
    for floor in floors:
        if not isinstance(floor, dict):
            continue
        for track, value in floor.items():
            try:
                value = int(value)
            except (TypeError, ValueError):
                continue
            merged[track] = max(merged.get(track, 0), value)
    return merged


def _md_frontmatter_next_seq(text: str) -> dict:
    try:
        return dict(parse_topic_md(text).next_seq)
    except (ValueError, UnsupportedSchemaVersion):
        return {}


def legacy_entity_cleanup(store: StoreContext, conn: sqlite3.Connection) -> list[dict]:
    """doctor 专属：收敛旧引擎逐字段过转义遗留的条目行（读命令路径零写）。

    命中判据：条目行含 `&#8212;` 字节且当前 md 字节 ≠ 新语义渲染的链重放文本字节。
    字节已相等（语义必需实体行或字面量实体内容）→ 零命中零报告，天然幂等；
    链不可重放的主题静默跳过零报告（其 md 修复归 `_repair_topic_mds` 级联语义管辖）。
    `next_seq` floor 取 md frontmatter 与 DB 的逐轨 max，且 DB `next_seq_json` 先行
    提交后再覆写 md——避免 md 写完即崩溃时 DB 回滚致下次以低水位重放而编号回退。
    """
    reports: list[dict] = []
    rows = conn.execute(
        "SELECT topic_id, head_hop, next_seq_json FROM topics"
    ).fetchall()
    for row in rows:
        topic_id, head = row["topic_id"], row["head_hop"]
        md_path = store.topics_dir / f"{topic_id}.md"
        if not md_path.is_file():
            continue
        try:
            md_text = md_path.read_text(encoding="utf-8")
        except OSError:
            continue
        if not _item_lines_contain_entity(md_text):
            continue
        chain = _walk_origin_chain(store, head, topic_id)[0]
        if chain is None:
            continue  # 链不可重放：静默跳过零报告
        try:
            rep = _replay_chain(topic_id, chain)
        except ValueError:
            continue
        try:
            db_floor = json.loads(row["next_seq_json"])
        except ValueError:
            db_floor = {}
        floor = _next_seq_floor(_md_frontmatter_next_seq(md_text), db_floor)
        text = _render_replayed_text(rep, chain[-1].sha, floor)
        if text == md_text:
            continue  # 语义必需实体行 / 字面量实体内容：字节已等于语义渲染
        conn.execute(
            "UPDATE topics SET next_seq_json=? WHERE topic_id=?",
            (json.dumps(rep.doc.next_seq, ensure_ascii=False, sort_keys=True), topic_id),
        )
        conn.commit()  # DB 水位先落盘（先于 md 覆写，防崩溃窗口编号回退）
        atomic_write_text(md_path, text)
        conn.execute(
            "UPDATE topics SET md_sha256=? WHERE topic_id=?",
            (sha256_text(text), topic_id),
        )
        refresh_match_index(conn, topic_id, rep.doc, sha256_text(text))
        conn.commit()
        reports.append(
            {
                "name": "legacy_entity_cleanup",
                "status": "repaired",
                "detail": f"{topic_id}（过转义实体收敛）",
            }
        )
    return reports


# ---------- ⑤ 引用中 hop 分类（D-P20 收紧 + D-P35 窗口） ----------

def _amend_pending(store: StoreContext) -> dict | None:
    path = store.root / _AMEND_PENDING_NAME
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _roll_forward_amend(
    store: StoreContext,
    conn: sqlite3.Connection,
    hop_id: str,
    topic_id: str,
    loaded: LoadedHop,
) -> Path:
    """amend 崩溃窗口收口：以文件为准重算该主题派生行与 md（D-P20/35）。

    返回待删的 pending 记录路径——延后到事务提交后删除；回滚时记录仍在，
    下一轮自愈可凭记录重新判定窗口，不会把刚改写的 head 误判损坏。
    """
    chain = _walk_origin_chain(store, hop_id, topic_id)[0]
    topic_row = conn.execute(
        "SELECT next_seq_json FROM topics WHERE topic_id=?", (topic_id,)
    ).fetchone()
    try:
        floor = json.loads(topic_row["next_seq_json"]) if topic_row is not None else {}
        if not isinstance(floor, dict):
            floor = {}
    except ValueError:
        floor = {}
    rep = _replay_chain(topic_id, chain)
    text = _render_replayed_text(rep, loaded.sha, floor)
    atomic_write_text(store.topics_dir / f"{topic_id}.md", text)
    conn.execute(
        "DELETE FROM item_hops WHERE topic_id=? AND hop_id=?", (topic_id, hop_id)
    )
    conn.execute(
        "DELETE FROM item_links WHERE topic_id=? AND hop_id=?", (topic_id, hop_id)
    )
    conn.executemany(
        "INSERT OR REPLACE INTO item_hops(topic_id, item_id, hop_id, op, seq_order)"
        " VALUES(?,?,?,?,?)",
        [row for row in rep.item_hops_rows if row[2] == hop_id],
    )
    conn.executemany(
        "INSERT OR REPLACE INTO item_links(topic_id, item_id, hop_id, link_type,"
        " src_topic_id, src_item_id, origin_hop) VALUES(?,?,?,?,?,?,?)",
        [row for row in rep.item_links_rows if row[2] == hop_id],
    )
    conn.execute(
        "UPDATE hops SET md_sha256=?, summary=?, next_focus=?, created_at=?, actor=? WHERE hop_id=?",
        (
            loaded.sha,
            str(loaded.hop.header.get("summary", "")),
            str(loaded.hop.header.get("next_focus", "")),
            str(loaded.hop.header.get("created_at", "")),
            str(loaded.hop.header.get("actor", "")),
            hop_id,
        ),
    )
    conn.execute(
        "UPDATE topics SET title=?, head_hop=?, updated_at=?, last_actor=?, next_focus=?,"
        " next_seq_json=?, md_sha256=? WHERE topic_id=?",
        (
            rep.doc.title,
            rep.doc.head_hop,
            rep.doc.updated_at,
            rep.doc.last_actor,
            str(loaded.hop.header.get("next_focus", "")),
            json.dumps(rep.doc.next_seq, ensure_ascii=False, sort_keys=True),
            sha256_text(text),
            topic_id,
        ),
    )
    refresh_match_index(conn, topic_id, rep.doc, sha256_text(text))
    rewrite_topic_knowledge_refs(conn, topic_id, loaded.hop.header)
    return store.root / _AMEND_PENDING_NAME


def _classify_referenced_hops(
    store: StoreContext, conn: sqlite3.Connection
) -> tuple[list[dict], list[str], list[Path]]:
    """缺失 → 断链跳过（sha=MISSING，不级联）；sha 失配 → 仅 amend 窄窗口 roll-forward
    （须与 .topicdock-amend-pending.json 记录匹配，D-P35）；其余一切失配/不可解析 = 损坏
    → 依赖主题按 DB 闭包级联删除 + 清理损坏文件。

    返回 (报告, 级联主题, 延后到提交后删除的文件)。
    """
    reports: list[dict] = []
    cascade_ids: list[str] = []
    deferred: list[Path] = []
    pending = _amend_pending(store)
    head_topics: dict[str, list[str]] = {}
    for row in conn.execute("SELECT topic_id, head_hop FROM topics").fetchall():
        head_topics.setdefault(row["head_hop"], []).append(row["topic_id"])
    damaged: set[str] = set()
    for row in conn.execute("SELECT hop_id, md_sha256 FROM hops").fetchall():
        hop_id = row["hop_id"]
        loaded = _load_hop(store, hop_id)
        if loaded is None:
            path = store.hops_dir / hop_file_name(hop_id)
            if not path.is_file():
                if row["md_sha256"] != "MISSING":
                    conn.execute(
                        "UPDATE hops SET md_sha256='MISSING' WHERE hop_id=?", (hop_id,)
                    )
                    reports.append(
                        {
                            "name": "hop_missing",
                            "status": "repaired",
                            "detail": f"{hop_id} 置 MISSING（断链跳过，不级联）",
                        }
                    )
                continue
            damaged.add(hop_id)  # 存在但不可解析/头失配 = 损坏
            continue
        if loaded.sha == row["md_sha256"]:
            continue
        # sha 失配 → roll-forward 窄窗口（D-P20/35）
        rollable = (
            isinstance(pending, dict)
            and pending.get("hop_id") == hop_id
            and pending.get("expected_sha") == loaded.sha
            and hop_id in head_topics
            and live_refs(conn, hop_id) == 1
        )
        if rollable:
            topic_id = head_topics[hop_id][0]
            md_path = store.topics_dir / f"{topic_id}.md"
            md_text = (
                md_path.read_text(encoding="utf-8") if md_path.is_file() else ""
            )
            topic_row = conn.execute(
                "SELECT md_sha256 FROM topics WHERE topic_id=?", (topic_id,)
            ).fetchone()
            md_intact = bool(topic_row) and sha256_text(md_text) == topic_row["md_sha256"]
            md_sha12 = ""
            if md_intact:
                try:
                    md_doc = parse_topic_md(md_text)
                    md_sha12 = md_doc.latest.sha12 if md_doc.latest is not None else ""
                except ValueError:
                    md_sha12 = ""
            window_ok = md_intact and (
                md_sha12 == loaded.sha[:12] or md_sha12 == row["md_sha256"][:12]
            )
            chain_ok = _walk_origin_chain(store, hop_id, topic_id)[0] is not None
            if window_ok and chain_ok:
                try:
                    deferred.append(_roll_forward_amend(store, conn, hop_id, topic_id, loaded))
                except ValueError:
                    damaged.add(hop_id)  # 重放失败 = 文件不可信，按损坏处理
                    continue
                reports.append(
                    {"name": "amend_rollforward", "status": "repaired", "detail": f"{hop_id}"}
                )
                pending = None
                continue
        damaged.add(hop_id)
    if damaged:
        # 按 DB hop_edges 闭包判定全部依赖主题：fork 后代对共享祖先的依赖同样覆盖，
        # 且不读文件——共享祖先「存在但不可解析」时 own 链视角会漏判。
        for row in conn.execute("SELECT topic_id, head_hop FROM topics").fetchall():
            if _db_reachable(conn, row["head_hop"]) & damaged:
                cascade_ids.append(row["topic_id"])
    return reports, cascade_ids, deferred


def _db_reachable(conn: sqlite3.Connection, head_hop: str) -> set[str]:
    """head 沿 hop_edges 父方向的 DB 闭包（纯表查询，不读文件）。"""
    closure: set[str] = set()
    stack = [head_hop]
    while stack:
        hop_id = stack.pop()
        if hop_id in closure:
            continue
        closure.add(hop_id)
        for row in conn.execute(
            "SELECT parent_hop FROM hop_edges WHERE child_hop=?", (hop_id,)
        ).fetchall():
            stack.append(row["parent_hop"])
    return closure


def _sweep_stale_pending(
    store: StoreContext, conn: sqlite3.Connection
) -> tuple[list[dict], list[Path]]:
    """残留 pending 清扫：与当前态一致的记录（amend 已完全持久化、仅记录删除崩溃）
    或引用跳已无 DB 行的记录，判定为残留；返回 (报告, 提交后删除路径)——
    删除一律延后到事务提交之后，回滚时记录仍在，供下一轮窗口判定。

    仍有 sha 失配的记录留给 ⑤ 窗口判定，不在本步处置。
    """
    reports: list[dict] = []
    files: list[Path] = []
    pending = _amend_pending(store)
    if pending is None:
        return reports, files
    pending_path = store.root / _AMEND_PENDING_NAME
    hop_id = str(pending.get("hop_id", ""))
    row = conn.execute("SELECT md_sha256 FROM hops WHERE hop_id=?", (hop_id,)).fetchone()
    if row is None:
        files.append(pending_path)
        reports.append(
            {"name": "pending_sweep", "status": "deleted", "detail": f"{hop_id} 已无归属"}
        )
        return reports, files
    loaded = _load_hop(store, hop_id)
    if loaded is not None and loaded.sha == row["md_sha256"]:
        files.append(pending_path)
        reports.append(
            {"name": "pending_sweep", "status": "deleted", "detail": "amend 已持久化"}
        )
    return reports, files


# ---------- ④ 孤儿 hop 清理 ----------

def _cleanup_orphan_hops(
    store: StoreContext,
    conn: sqlite3.Connection,
    protected: set | None = None,
) -> list[dict]:
    """不在任何存活 topics.head 可达集内的分片文件 → 删除（保护集一律跳过）。"""
    reports: list[dict] = []
    protected = protected or set()
    live: set[str] = set()
    stack = [
        row["head_hop"] for row in conn.execute("SELECT head_hop FROM topics")
    ]
    while stack:
        hop_id = stack.pop()
        if hop_id in live:
            continue
        live.add(hop_id)
        for row in conn.execute(
            "SELECT parent_hop FROM hop_edges WHERE child_hop=?", (hop_id,)
        ):
            stack.append(row["parent_hop"])
    for hop_path in sorted(store.hops_dir.glob("hop-*.md")):
        match = _HOP_FILE_RE.match(hop_path.name)
        if match is None:
            continue
        if hop_path in protected:
            continue
        if f"H{int(match.group(1)):03d}" not in live:
            hop_path.unlink()
            reports.append(
                {"name": "orphan_cleanup", "status": "deleted", "detail": hop_path.name}
            )
    return reports


# ---------- 级联执行（heal 路径，不压 undo） ----------

def _execute_heal_cascade(
    conn: sqlite3.Connection, store: StoreContext, topic_ids: list[str]
) -> tuple[list[dict], list[Path]]:
    """级联删除损坏主题（调用方事务内执行 DB 部分，文件删除延后到提交后）。"""
    reports: list[dict] = []
    files: list[Path] = []
    topic_ids = list(dict.fromkeys(topic_ids))
    if not topic_ids:
        return reports, files
    plan = plan_cascade(conn, store, topic_ids)
    apply_cascade(conn, plan)
    for topic_id in topic_ids:
        md_path = store.topics_dir / f"{topic_id}.md"
        if md_path.is_file():
            files.append(md_path)
        reports.append(
            {"name": "cascade_delete", "status": "deleted", "detail": f"损坏主题 {topic_id}"}
        )
    for hop_id in plan.dead_hops:
        hop_path = store.hops_dir / hop_file_name(hop_id)
        if hop_path.is_file():
            files.append(hop_path)
    return reports, files


# ---------- 自愈总入口 ----------

def ensure_store_healthy(store: StoreContext) -> tuple[sqlite3.Connection, list[dict]]:
    """七步自愈序 ⑦→⑥→③→①→②→⑤→④（D-P21），返回 (conn, 巡检报告)。

    版本守卫先于一切写盘/删盘（高版本 store 抛 UnsupportedSchemaVersion）；
    ⑦ DB 缺失/损坏 → 冷重建（quick_check 探测）；健康库探测连接直接升格为工作
    连接（免二次 connect），升格前补齐与 `get_or_create_db` 同款幂等初始化；
    级联文件删除在事务提交后执行，回滚路径关闭连接。③→⑤ 的「重采纳后又判定
    损坏」在同一轮内闭环：重采纳的主题会立刻被 ⑤ 的 DB 闭包判定再次级联，
    不会复活损坏数据。
    """
    global _FTS5_AVAILABLE
    reports: list[dict] = []
    pending_stuck = False
    if (store.root / _TOMBSTONE_PENDING_NAME).is_file():
        outcome = _consume_tombstone_pending(store)
        if outcome["status"] == "converged":
            reports.append(
                {
                    "name": "tombstone_pending",
                    "status": "repaired",
                    "detail": outcome.get("detail", ""),
                }
            )
        else:
            pending_stuck = True
            reports.append(
                {
                    "name": "tombstone_pending",
                    "status": "invalid",
                    "detail": outcome.get(
                        "detail", "存在卡住的 pending 日志，写入已冻结"
                    ),
                }
            )
    need_rebuild = not store.db_path.is_file()
    probe: sqlite3.Connection | None = None
    knowledge_scan: KnowledgeScan | None = None
    if not need_rebuild:
        probe = sqlite3.connect(str(store.db_path))
        probe.row_factory = sqlite3.Row
        try:
            assert_db_schema_supported(probe)
            probe.execute("SELECT COUNT(*) FROM meta")
            # 版本守卫之后、七步自愈之前：建表 + 廉价健康检查（损坏则重建空表）
            for ensure_index in (ensure_match_index, ensure_knowledge_index):
                try:
                    ensure_index(probe)
                except sqlite3.DatabaseError as exc:
                    if str(exc) == _FTS5_MISSING_MODULE_MESSAGE:
                        # 精确等于缺模块才视为索引不可用：沿用现有 DB，迁移报 unavailable
                        _FTS5_AVAILABLE = False
                    elif pending_stuck:
                        # A1：卡住态下派生索引故障不触发冷重建，交 migrate_* 原地降级/恢复
                        continue
                    else:
                        raise
            check = probe.execute("PRAGMA quick_check").fetchone()
            if check is None or str(check[0]).lower() != "ok":
                need_rebuild = True
            else:
                # 单通 scandir：版本守卫/③/①/② 共享同一份未改文件集。
                knowledge_scan = _build_knowledge_scan(store, probe)
        except sqlite3.DatabaseError as exc:
            if str(exc) == _FTS5_MISSING_MODULE_MESSAGE:
                # quick_check 自身抛缺模块：沿用现有 DB，迁移报 unavailable
                _FTS5_AVAILABLE = False
            else:
                need_rebuild = True  # 核心表不可读 / 索引故障（非卡住态）= 按损坏处置
        except BaseException:
            probe.close()
            raise
    if need_rebuild:
        if probe is not None:
            # rebuild 的 os.replace 前先关旧探测连接：防脱链 inode 的 WAL 清理竞态。
            probe.close()
        _raise_on_newer_schema(store)
        reports.extend(rebuild_db_from_markdown(store))
        conn = get_or_create_db(store)
    else:
        assert probe is not None
        try:
            _raise_on_newer_schema(
                store,
                (
                    knowledge_scan.version_candidate_paths()
                    if knowledge_scan is not None
                    else None
                ),
            )
            # 复用前补齐 get_or_create_db 同款幂等初始化。
            probe.executescript(_SCHEMA_SQL)
            probe.execute("PRAGMA foreign_keys = ON")
            probe.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', '1')"
            )
            probe.commit()
        except BaseException:
            probe.close()
            raise
        conn = probe
    deferred_files: list[Path] = []
    if knowledge_scan is None:
        knowledge_scan = KnowledgeScan()
    pending_protected: set = set()
    if pending_stuck:
        overlay = _pending_suppression_overlay(store)
        if overlay is not None:
            for rel in overlay.get("declared_paths", ()):
                pending_protected.add(_pending_join(store, rel))
    tombstone_ledger, ledger_corrupt = read_tombstones_ledger(store)
    try:
        reports.append(_repair_meta_json(store, conn))
        if not pending_stuck:
            adopt_reports, adopt_files = _adopt_crashed_topics(store, conn)
            reports.extend(adopt_reports)
            deferred_files.extend(adopt_files)
            knowledge_adopt_reports, knowledge_adopt_files = _adopt_crashed_knowledge(
                store, conn, knowledge_scan, tombstone_ledger, ledger_corrupt
            )
            reports.extend(knowledge_adopt_reports)
            deferred_files.extend(knowledge_adopt_files)
            reports.extend(
                _cleanup_wild_files(store, conn, knowledge_scan, ledger_corrupt)
            )
        md_reports, md_cascades = _repair_topic_mds(store, conn, pending_protected)
        reports.extend(md_reports)
        knowledge_md_reports, knowledge_files = _repair_knowledge_mds(
            store, conn, knowledge_scan, pending_protected
        )
        reports.extend(knowledge_md_reports)
        deferred_files.extend(knowledge_files)
        hop_reports, hop_cascades, hop_deferred = _classify_referenced_hops(store, conn)
        reports.extend(hop_reports)
        deferred_files.extend(hop_deferred)
        sweep_reports, sweep_files = _sweep_stale_pending(store, conn)
        reports.extend(sweep_reports)
        deferred_files.extend(sweep_files)
        cascades = list(dict.fromkeys(md_cascades + hop_cascades))
        if cascades:
            cascade_reports, cascade_files = _execute_heal_cascade(conn, store, cascades)
            reports.extend(cascade_reports)
            deferred_files.extend(cascade_files)
        krev_reports, krev_files = _compact_old_krevs(store, conn, knowledge_scan)
        reports.extend(krev_reports)
        deferred_files.extend(krev_files)
        # 七步之后、命令提交之前：一次性索引迁移（正常时零追加、零写入）
        match_report = migrate_match_index(store, conn)
        if match_report is not None:
            reports.append(match_report)
        if knowledge_scan.available:
            knowledge_report = migrate_knowledge_index(store, conn)
            if knowledge_report is not None:
                reports.append(knowledge_report)
        if not pending_stuck and not ledger_corrupt:
            _sync_knowledge_tombstones_table(conn, tombstone_ledger)
        conn.commit()
    except BaseException:
        conn.rollback()
        conn.close()
        raise
    for path in deferred_files:
        path.unlink(missing_ok=True)
    if not pending_stuck:
        reports.extend(_cleanup_orphan_hops(store, conn))
    return conn, reports


# ---------- 外部关联文件探测 ----------

def probe_artifact_links(doc: TopicDoc, workspace: Path | None) -> list[dict]:
    """关联文件存活探测：存在 → ok；缺失 → 工作区同名探测（深度 ≤3，跳 node_modules/.git
    等隐藏目录）→ 命中附 new_path（moved）；未命中 → missing（渲染层输出 ⚠️ 跳过读取）。"""
    out: list[dict] = []
    for name, path_text, note in doc.artifacts:
        entry = {"name": name, "path": path_text, "note": note or "", "status": "ok"}
        target = Path(path_text).expanduser()
        if target.is_file():
            out.append(entry)
            continue
        entry["status"] = "missing"
        if workspace is not None and Path(workspace).is_dir():
            hit = _probe_same_name(Path(workspace), target.name)
            if hit is not None:
                entry["status"] = "moved"
                entry["new_path"] = str(hit)
        out.append(entry)
    return out


def _probe_same_name(workspace: Path, basename: str, max_depth: int = 3) -> Path | None:
    skip = {"node_modules", ".git", "__pycache__", ".topicdock"}
    stack = [(workspace, 0)]
    while stack:
        directory, depth = stack.pop()
        if depth > max_depth:
            continue
        try:
            entries = list(os.scandir(directory))
        except OSError:
            continue
        for entry in entries:
            if entry.is_file(follow_symlinks=False) and entry.name == basename:
                return Path(entry.path)
            if (
                entry.is_dir(follow_symlinks=False)
                and not entry.name.startswith(".")
                and entry.name not in skip
            ):
                stack.append((Path(entry.path), depth + 1))
    return None
