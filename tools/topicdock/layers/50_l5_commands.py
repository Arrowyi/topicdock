# ===================== L5: Commands =====================
"""L5: 命令实现层 —— 本里程碑仅 cmd_init；save/match 等由后续里程碑填充。"""


def cmd_init(args: argparse.Namespace) -> tuple[dict, int]:
    """`topicdock init --scope global|local [--path <dir>]` —— 幂等初始化 store。

    - 落点: 有 --path 用之；否则 global → ~/.topicdock/、local → <cwd>/.topicdock/。
    - 创建 root/、topics/、hops/、.gitignore（内容一致则不重写）、meta（不存在或
      损坏时写默认值，已存在且合法则保留）；禁止创建 topicdock.db（惰性建库）。
    - 仅当给了 --path 时写指针配置（global → ~/.agents/topicdock/config.json，
      local → <cwd>/.agents/topicdock.json），内容 {"store_dir": "<abs>"}。
    """
    has_path = bool(getattr(args, "path", None))
    if has_path:
        store = Path(args.path).expanduser().resolve()
    elif args.scope == "global":
        store = Path.home() / ".topicdock"
    else:
        store = Path.cwd() / ".topicdock"
    created = not store.exists()
    store.mkdir(parents=True, exist_ok=True)
    (store / "topics").mkdir(exist_ok=True)
    (store / "hops").mkdir(exist_ok=True)
    (store / "tombstones").mkdir(exist_ok=True)

    ctx = StoreContext(store)
    ctx.ensure_gitignore()

    existing_meta: object = None
    if ctx.meta_path.exists():
        try:
            existing_meta = json.loads(ctx.meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing_meta = None
    if not isinstance(existing_meta, dict):
        ctx.write_meta(_default_meta())

    if has_path:
        pointer_path = (
            Path.home() / ".agents" / "topicdock" / "config.json"
            if args.scope == "global"
            else Path.cwd() / ".agents" / "topicdock.json"
        )
        pointer_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            pointer_path,
            json.dumps({"store_dir": str(store)}, ensure_ascii=False, indent=2) + "\n",
        )

    result = {"status": "OK", "store_dir": str(store), "scope": args.scope, "created": created}
    return result, EXIT_OK


# ---------- cmd_save 写路径核心（design §4.3(1)，D-P24/25/26/33/35） ----------

_TOPIC_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_ITEM_ID_RE = re.compile(r"^[CRQA]\d+$")


class InvalidInput(Exception):
    """载荷校验失败等输入类错误 → 退出码 7。"""


class TopicNotFoundError(Exception):
    """主题不存在 → 退出码 5。"""


class ItemNotFoundError(Exception):
    """条目不存在 → 退出码 5。"""


class StaleBase(Exception):
    """base 失步（D-P24）→ 退出码 4；payload 为 STALE 载荷。"""

    def __init__(self, payload: dict) -> None:
        super().__init__(payload.get("detail", "STALE_BASE"))
        self.payload = payload


def _save_field_map(track: str, status: str | None, mutation: dict) -> dict:
    """载荷字段 → hop 块字段名（design §4.2 块模板；仅收录显式提供的字段）。"""
    fields: dict[str, str] = {}
    if mutation.get("statement") is not None:
        fields["结论正文"] = str(mutation["statement"])
    if mutation.get("basis") is not None:
        key = {"R": "一句话原因", "A": "断点"}.get(track, "一句话依据")
        fields[key] = str(mutation["basis"])
    if mutation.get("rationale"):
        fields["推导与权衡"] = str(mutation["rationale"])
    if mutation.get("evidence_detail"):
        key = "核心证据 (verified)" if status == "verified" else "核心证据 (inferred)"
        fields[key] = str(mutation["evidence_detail"])
    if mutation.get("review_cond"):
        fields["重审条件"] = str(mutation["review_cond"])
    return fields


def _item_fields_snapshot(item) -> dict:
    """inherit 块的全量条目快照字段（D-P22：操作后完整状态）。"""
    fields: dict[str, str] = {}
    if item.statement:
        fields["结论正文"] = item.statement
    if item.basis is not None:
        key = {"R": "一句话原因", "A": "断点"}.get(item.track, "一句话依据")
        fields[key] = item.basis
    if item.rationale:
        fields["推导与权衡"] = item.rationale
    if item.evidence_detail:
        key = "核心证据 (verified)" if item.evidence_status == "verified" else "核心证据 (inferred)"
        fields[key] = item.evidence_detail
    if item.review_cond:
        fields["重审条件"] = item.review_cond
    return fields


def _require_topic_item(doc, item_id: str) -> None:
    item = _find_item(doc, item_id)
    if item is None:
        raise ItemNotFoundError(f"条目不存在: {item_id}")
    return item


def _normalize_artifacts(payload_artifacts, base_snapshot: list | None) -> list:
    """D-P33 流转：省略/None → 继承 base 快照；[] → 清空；新列表 → 一律显式保留。

    外部链接是否存活交由读面 `probe_artifact_links` 探测（status: ok/moved/missing），
    写侧不再静默删除死链（design §3.2）。
    """
    if payload_artifacts is None:
        return [dict(a) for a in (base_snapshot or [])]
    if not isinstance(payload_artifacts, list):
        raise InvalidInput("artifacts 必须是列表")
    normalized = []
    for entry in payload_artifacts:
        if not isinstance(entry, dict) or "path" not in entry:
            raise InvalidInput(f"artifacts 条目非法: {entry!r}")
        normalized.append(
            {
                "name": str(entry.get("name", Path(str(entry["path"])).name)),
                "path": str(entry["path"]),
                "note": str(entry.get("note", "") or ""),
            }
        )
    return normalized


def _make_allocator(conn, topic_id: str, doc) -> tuple[dict, callable]:
    """条目号分配器：L3 next_seq_for_topic 起步（max(frontmatter, used+1)，F13 M5 约束）。"""
    counters = next_seq_for_topic(conn, topic_id, doc)

    def allocate(track: str) -> int:
        number = int(counters.get(track, 1) or 1)
        counters[track] = number + 1
        return number

    return counters, allocate


def _guard_item_separators(mutation: dict, op) -> None:
    """存期守卫：statement/basis 不得内嵌完整条目分隔符（按渲染拼接语义域）。

    判据同时覆盖三种形态：单独 statement、单独 basis、以及「结构分隔符 + basis」
    拼接段——后者在分隔符本体位置之外仍出现完整分隔符模式时（basis 以无前导空格
    的 `— 断点: ` 等开头，借结构分隔符尾空格形成高位假分隔符）即判歧义。依据/
    原因/断点文本应放入 basis 字段，由渲染端生成结构分隔符；hop 富字段
    （rationale/evidence_detail/review_cond 的分片多行格式）不在守卫范围。
    """
    statement = mutation.get("statement")
    basis = mutation.get("basis")
    context = str(op or "mutation")
    item_id = mutation.get("item_id") or mutation.get("from_item")
    if item_id:
        context = f"{context} 条目 {item_id}"
    elif mutation.get("track"):
        context = f"{context}（{mutation.get('track')} 轨）"
    hint = "请将依据/原因/断点文本放入 basis 字段，由渲染端生成结构分隔符"
    # 判定副本先按渲染语义压平（\n / \r → 空格）；落盘数据本身不做任何改写
    flat_statement = (
        _flatten_item_text(str(statement)) if statement is not None else None
    )
    flat_basis = _flatten_item_text(str(basis)) if basis is not None else None
    for field, text in (("statement", flat_statement), ("basis", flat_basis)):
        if text is None:
            continue
        if any(sep in text for sep in _ITEM_SEPARATORS):
            raise InvalidInput(
                f"{context} 的 {field} 内嵌完整条目分隔符"
                f"（形如「 — 依据(...): 」「 — 原因: 」「 — 断点: 」）；{hint}"
            )
    if flat_basis is not None and any(
        (" " + flat_basis).startswith(sep) for sep in _ITEM_SEPARATORS
    ):
        raise InvalidInput(
            f"{context} 的 basis 以无前导空格分隔符开头，与结构分隔符尾空格拼接歧义；{hint}"
        )


def _normalize_mutations(
    conn, topic_id: str, doc, rep, mutations: list, allocate
) -> list:
    """载荷 mutations → 规范化 HopBlock 序列（逐条按 design §4.3(1) 状态转移矩阵校验）。"""
    if not isinstance(mutations, list):
        raise InvalidInput("mutations 必须是数组")
    blocks: list = []
    created_here: dict = {}  # 本载荷刚建条目（amend 合并规则的容许域）
    for mutation in mutations:
        if not isinstance(mutation, dict):
            raise InvalidInput(f"mutation 必须是对象: {mutation!r}")
        op = mutation.get("op")
        _guard_item_separators(mutation, op)  # 新建/amend/fork/force-merge 全载荷路径共用
        if op == "create":
            track = mutation.get("track")
            if track not in _TRACKS:
                raise InvalidInput(f"create 轨道非法: {track!r}")
            status = mutation.get("evidence_status")
            if status is not None and status not in ("verified", "inferred"):
                raise InvalidInput(f"evidence_status 非法: {status!r}")
            a_state = None
            if track == "A":
                a_state = mutation.get("state", " ")
                if a_state not in ("x", "~", " "):
                    raise InvalidInput(f"A 轨状态非法: {a_state!r}")
            item_id = f"{track}{allocate(track)}"
            block = HopBlock(
                item_id=item_id, op="create", status=status, a_state=a_state,
                fields=_save_field_map(track, status, mutation),
            )
            blocks.append(block)
            created_here[item_id] = block
        elif op == "update":
            item_id = str(mutation.get("item_id", ""))
            if not _ITEM_ID_RE.fullmatch(item_id):
                raise InvalidInput(f"update item_id 非法: {item_id!r}")
            if item_id in created_here:
                track = _track_of(item_id)
            else:
                item = _require_topic_item(doc, item_id)
                track = item.track
            status = mutation.get("evidence_status")
            if status is not None and status not in ("verified", "inferred"):
                raise InvalidInput(f"evidence_status 非法: {status!r}")
            a_state = mutation.get("state") if track == "A" else None
            if a_state is not None and a_state not in ("x", "~", " "):
                raise InvalidInput(f"A 轨状态非法: {a_state!r}")
            blocks.append(
                HopBlock(
                    item_id=item_id, op="update", status=status, a_state=a_state,
                    fields=_save_field_map(track, status, mutation),
                )
            )
        elif op == "overturn":
            from_item = str(mutation.get("from_item", ""))
            if from_item not in created_here:
                source = _require_topic_item(doc, from_item)
                if source.track != "C":
                    raise InvalidInput(f"overturn 仅适用于 [C] 条目: {from_item}")
            elif _track_of(from_item) != "C":
                raise InvalidInput(f"overturn 仅适用于 [C] 条目: {from_item}")
            status = mutation.get("evidence_status")
            item_id = f"R{allocate('R')}"
            origin_hop = rep.create_hops.get(from_item, "")
            blocks.append(
                HopBlock(
                    item_id=item_id, op="overturn", from_items=[from_item],
                    origin=f"{topic_id}:{from_item}@{origin_hop}", status=status,
                    fields=_save_field_map("R", status, mutation),
                )
            )
        elif op == "resolve":
            from_item = str(mutation.get("from_item", ""))
            if from_item not in created_here:
                source = _require_topic_item(doc, from_item)
                if source.track != "Q":
                    raise InvalidInput(f"resolve 仅适用于 [Q] 条目: {from_item}")
            elif _track_of(from_item) != "Q":
                raise InvalidInput(f"resolve 仅适用于 [Q] 条目: {from_item}")
            into = mutation.get("into_track")
            if into not in (None, "C", "R"):
                raise InvalidInput(f"into_track 非法: {into!r}")
            origin_hop = rep.create_hops.get(from_item, "")
            if into is None:
                blocks.append(
                    HopBlock(
                        item_id=from_item, op="resolve", from_items=[from_item],
                        fields=_save_field_map("Q", None, mutation),
                    )
                )
            else:
                status = mutation.get("evidence_status")
                if status is not None and status not in ("verified", "inferred"):
                    raise InvalidInput(f"evidence_status 非法: {status!r}")
                item_id = f"{into}{allocate(into)}"
                blocks.append(
                    HopBlock(
                        item_id=item_id, op="resolve", from_items=[from_item],
                        origin=f"{topic_id}:{from_item}@{origin_hop}", status=status,
                        fields=_save_field_map(into, status, mutation),
                    )
                )
        elif op == "fold":
            from_items = mutation.get("from_items")
            if not isinstance(from_items, list) or not from_items:
                raise InvalidInput("fold from_items 必须是非空数组")
            for from_id in from_items:
                from_id = str(from_id)
                if from_id in created_here:
                    if created_here[from_id].a_state != "x":
                        raise InvalidInput(
                            f"fold 仅适用于已完成 [x] 的 [A] 条目: {from_id}"
                        )
                    continue
                item = _require_topic_item(doc, from_id)
                if item.track != "A" or item.a_state != "x":
                    raise InvalidInput(
                        f"fold 仅适用于已完成 [x] 的 [A] 条目: {from_id}"
                    )
            item_id = f"A{allocate('A')}"
            blocks.append(
                HopBlock(
                    item_id=item_id, op="fold",
                    from_items=[str(i) for i in from_items],
                    fields=_save_field_map("A", None, mutation),
                )
            )
        elif op == "retract":
            item_id = str(mutation.get("item_id", ""))
            if not _ITEM_ID_RE.fullmatch(item_id):
                raise InvalidInput(f"retract item_id 非法: {item_id!r}")
            if item_id not in created_here:
                _require_topic_item(doc, item_id)
            blocks.append(HopBlock(item_id=item_id, op="retract"))
        else:
            raise InvalidInput(f"未知 op: {op!r}")
    return blocks


def _touched_items(mutations: list) -> set:
    """载荷触及的既有条目集合（create 不算冲突，D-P24）；对畸形载荷静默跳过。"""
    touched: set = set()
    for mutation in mutations:
        if not isinstance(mutation, dict):
            continue
        op = mutation.get("op")
        if op in ("update", "retract"):
            touched.add(str(mutation.get("item_id", "")))
        elif op == "overturn":
            touched.add(str(mutation.get("from_item", "")))
        elif op == "resolve":
            touched.add(str(mutation.get("from_item", "")))
        elif op == "fold":
            from_items = mutation.get("from_items")
            if isinstance(from_items, list):
                touched.update(str(i) for i in from_items)
    touched.discard("")
    return touched


def _merge_amend_blocks(old_blocks: list, new_blocks: list) -> list:
    """amend 合并规则（design §4.3(1) amend 列）：本跳刚建的条目在分片内就地收敛。"""
    merged = [replace(block) for block in old_blocks]

    def _created_block(item_id):
        for block in merged:
            if block.item_id == item_id and block.op == "create":
                return block
        return None

    for nb in new_blocks:
        if nb.op == "update":
            target = _created_block(nb.item_id)
            if target is not None:
                target.fields.update(nb.fields)
                if nb.status is not None:
                    target.status = nb.status
                if nb.a_state is not None:
                    target.a_state = nb.a_state
            else:
                merged.append(nb)
        elif nb.op == "retract":
            target = _created_block(nb.item_id)
            if target is not None:
                merged.remove(target)  # 刚 create 的 retract → 从分片抵消删除
            else:
                merged.append(nb)
        elif nb.op == "overturn":
            target = _created_block(nb.from_items[0])
            if target is not None:
                merged.remove(target)
                merged.append(
                    HopBlock(
                        item_id=nb.item_id, op="create", status=nb.status,
                        fields=dict(nb.fields),
                    )
                )  # 刚 create 的 overturn → 替换为 R<n>(op=create)
            else:
                merged.append(nb)
        elif nb.op == "resolve":
            target = _created_block(nb.from_items[0])
            if target is not None:
                merged.remove(target)
                if nb.item_id != nb.from_items[0]:
                    merged.append(
                        HopBlock(
                            item_id=nb.item_id, op="create", status=nb.status,
                            fields=dict(nb.fields),
                        )
                    )  # 刚建当跳即 resolve → 收敛为结果条目
            else:
                merged.append(nb)
        elif nb.op == "fold":
            created_ids = {b.item_id for b in merged if b.op == "create"}
            for block in [
                b for b in merged
                if b.op == "create" and b.item_id in set(nb.from_items)
            ]:
                merged.remove(block)
            new_from = [i for i in nb.from_items if i not in created_ids]
            existing_fold = next(
                (b for b in reversed(merged) if b.op == "fold"), None
            )
            if (
                existing_fold is not None
                and existing_fold.item_id not in set(nb.from_items)
                and new_from
            ):
                # fold 合并 from 集合（自引用既有 fold 结果时不并入，另起新块）
                existing_fold.from_items = list(
                    dict.fromkeys(
                        [i for i in existing_fold.from_items if i not in set(nb.from_items)]
                        + new_from
                    )
                )
                existing_fold.fields.update(nb.fields)
            elif new_from:
                merged.append(
                    HopBlock(
                        item_id=nb.item_id, op="fold", from_items=new_from,
                        fields=dict(nb.fields),
                    )
                )
            else:
                # from 全为本跳刚建条目：不并入既有 fold（否则改写另一条目正文），
                # 收敛为 create x 独立承载汇总（正文不丢）
                merged.append(
                    HopBlock(
                        item_id=nb.item_id, op="create", a_state="x",
                        fields=dict(nb.fields),
                    )
                )
        else:  # create / inherit
            merged.append(nb)
    return merged


def _apply_blocks_and_render(
    topic_id: str, doc, blocks, rep_old, hop_id: str, header: dict
) -> tuple:
    """新块应用到当前态并渲染（D-P22 正向路径）；返回 (md_text, delta ReplayedChain)。

    须在写任何文件之前调用——apply 抛错时零落盘。调用方随后自行写
    hop 分片并以 `hop_sha` 回填 `## 4.` 的 sha12 再渲染 md。
    """
    ctx = ApplyContext(hop_id=hop_id, new_seq=dict(doc.next_seq))
    delta = ReplayedChain(doc=doc)
    delta.create_hops.update(rep_old.create_hops)
    for item_id, hops in rep_old.records.items():
        # 全链 records 基座：既有条目的跨跳 update/retract 才有连续 seq_order（与
        # rebuild 同口径，六表恒等前提）；create_hops 基座供 fold 的 origin_hop 回退。
        delta.records.setdefault(item_id, []).extend(hops)
    delta.overturns.update(rep_old.overturns)
    for block in blocks:
        apply_hop_block(doc, block, ctx)
        _record_block_rows(topic_id, hop_id, block, delta)
    doc.next_seq = dict(ctx.new_seq)
    apply_hop(doc, header, [])  # 头部级字段唯一内核（D-P22）
    return doc, delta


def _render_md_with_tags(doc, records, overturns, head_sha: str) -> str:
    tags = {
        item_id: format_trace_tag(recs) for item_id, recs in records.items()
    }
    for item_id, (origin_hop, overturn_hop) in overturns.items():
        tags[item_id] = format_trace_tag(
            None, origin_hop=origin_hop, overturn_hop=overturn_hop
        )
    if doc.latest is not None:
        doc.latest.sha12 = head_sha[:12]
    return render_topic_md(doc, tags)


def _creating_op(block) -> bool:
    """块是否新建条目（create / inherit（fork·merge 续编）/ overturn 的 R /
    resolve 结果 / fold 的 A_new）。"""
    return block.op in ("create", "inherit") or (
        block.op == "resolve" and bool(block.from_items)
        and block.item_id != block.from_items[0]
    ) or block.op in ("overturn", "fold")


def _count_creates(blocks, exclude_ids: set | None = None) -> dict:
    """净新增条目计数：排除基态既有块已覆盖的同 id 条目（amend 合并口径）。"""
    counts: dict[str, int] = {}
    exclude = exclude_ids or set()
    for block in blocks:
        if _creating_op(block) and block.item_id not in exclude:
            track = _track_of(block.item_id)
            counts[track] = counts.get(track, 0) + 1
    return counts


def _anchor_echo(topic_id, head_hop, sha6, *, new_topic, amend, degraded_from, counts):
    parts = []
    for track in ("C", "R", "Q", "A"):
        if counts.get(track):
            parts.append(f"+{counts[track]}[{track}]")
    tail = " ".join(parts) or "无新增条目"
    if amend:
        return f"⚓ TopicDock: {topic_id} ({head_hop}@{sha6} amend | {tail})"
    if degraded_from:
        return (
            f"⚓ TopicDock: {topic_id} ({degraded_from} 已封板 → "
            f"自动新建 {head_hop}@{sha6} | {tail})"
        )
    if new_topic:
        return f"⚓ TopicDock: {topic_id} ({head_hop}@{sha6} 新建 | {tail})"
    return f"⚓ TopicDock: {topic_id} ({head_hop}@{sha6} | {tail})"


def _save_row_dict(row) -> dict:
    if row is None:
        return None
    keys = (
        "topic_id", "title", "head_hop", "updated_at", "last_actor",
        "next_focus", "next_seq_json", "md_sha256",
    )
    return {key: row[key] for key in keys}


def _clone_topic_doc(doc):
    """隔离纯内存预演用的 TopicDoc 深拷贝（经 L2 render/parse 回合）。"""
    return parse_topic_md(render_topic_md(doc, {}))


def _clone_replayed_chain(rep):
    clone = ReplayedChain(doc=_clone_topic_doc(rep.doc))
    clone.records = {
        item_id: list(hops) for item_id, hops in rep.records.items()
    }
    clone.create_hops = dict(rep.create_hops)
    clone.overturns = dict(rep.overturns)
    return clone


def _preflight_hop_commit(store, topic_id, header, blocks, base_rep):
    """allocate_hop_id 之前的隔离纯内存预演：与真实提交同基态 apply + 双渲染。

    `base_rep` 必须与 `_commit_new_hop` 实际传入的 `rep_old` 同源（含 head 缺失
    降级时由 md/DB 恢复的基态）；在克隆上 apply，避免污染真实提交基态。
    """
    try:
        probe_rep = _clone_replayed_chain(base_rep)
        hop_text = render_hop_md(HopDoc(header=header, blocks=list(blocks)))
        hop_sha = sha256_text(hop_text)
        probe_doc, delta = _apply_blocks_and_render(
            topic_id, probe_rep.doc, blocks, probe_rep,
            str(header["hop_id"]), header,
        )
        _render_md_with_tags(probe_doc, delta.records, delta.overturns, hop_sha)
    except (ValueError, json.JSONDecodeError) as exc:
        raise InvalidInput(f"载荷与主题状态不相容: {exc}") from exc


def _commit_new_hop(
    store, conn, *, topic_id, header, blocks, doc, rep_old, old_head,
    old_row, payload_summary, amend_meta, degraded_from=None,
    undo_op_type=None, undo_extra=None,
) -> dict:
    """四步落盘 ③④ 段（CAS 已过）：应用块（重放校验，失败零落盘）→ 渲染 →
    写分片 → 写 md（提交点）→ DB 行 + undo。"""
    hop_id = str(header["hop_id"])
    hop_doc = HopDoc(header=header, blocks=list(blocks))
    hop_text = render_hop_md(hop_doc)
    hop_sha = sha256_text(hop_text)
    try:
        doc, delta = _apply_blocks_and_render(
            topic_id, doc, blocks, rep_old, hop_id, header
        )
    except ValueError as exc:  # 重放失败 = 载荷与当前态不合法：零落盘
        raise InvalidInput(f"载荷与主题状态不相容: {exc}") from exc
    md_text = _render_md_with_tags(doc, delta.records, delta.overturns, hop_sha)
    md_path = store.topics_dir / f"{topic_id}.md"
    old_md_text = md_path.read_text(encoding="utf-8") if md_path.is_file() else None
    hop_path = store.hops_dir / hop_file_name(hop_id)
    atomic_write_text(hop_path, hop_text)  # 步骤 ②：先写分片（meta 已随分配更新）
    atomic_write_text(md_path, md_text)    # 步骤 ③：持久化提交点
    # 步骤 ④：DB 事务（调用方统一提交）
    conn.execute(
        "INSERT OR REPLACE INTO hops(hop_id, topic_origin, session_id, created_at,"
        " actor, summary, next_focus, ref_count, md_sha256) VALUES(?,?,?,?,?,?,?,0,?)",
        (
            hop_id, str(header["topic_origin"]), str(header.get("session_id", "")),
            str(header["created_at"]), str(header["actor"]),
            str(header.get("summary", "")), str(header.get("next_focus", "")), hop_sha,
        ),
    )
    for parent in [str(p) for p in (header.get("parents") or [])]:
        if parent:
            conn.execute(
                "INSERT OR IGNORE INTO hop_edges(parent_hop, child_hop) VALUES(?,?)",
                (parent, hop_id),
            )
    conn.executemany(
        "INSERT OR REPLACE INTO item_hops(topic_id, item_id, hop_id, op, seq_order)"
        " VALUES(?,?,?,?,?)",
        delta.item_hops_rows,
    )
    conn.executemany(
        "INSERT OR REPLACE INTO item_links(topic_id, item_id, hop_id, link_type,"
        " src_topic_id, src_item_id, origin_hop) VALUES(?,?,?,?,?,?,?)",
        delta.item_links_rows,
    )
    conn.execute(
        "INSERT OR REPLACE INTO topics(topic_id, title, head_hop, updated_at, last_actor,"
        " next_focus, next_seq_json, md_sha256) VALUES(?,?,?,?,?,?,?,?)",
        (
            topic_id, doc.title, hop_id, doc.updated_at, doc.last_actor,
            str(header.get("next_focus", "")),
            json.dumps(doc.next_seq, ensure_ascii=False, sort_keys=True),
            sha256_text(md_text),
        ),
    )
    refresh_match_index(conn, topic_id, doc, sha256_text(md_text))
    refresh_ref_counts(conn, [hop_id] + ([old_head] if old_head else []))
    created_files = []
    if old_md_text is None:
        created_files.append(str(md_path))
    undo_payload = {
        "pre_files": {str(md_path): old_md_text} if old_md_text is not None else {},
        "post_hashes": {str(md_path): sha256_text(md_text), str(hop_path): hop_sha},
        "old_row": old_row, "created": created_files, "new_hop": hop_id,
        "amend": bool(amend_meta), "degraded": degraded_from is not None,
        "degraded_from": degraded_from or "", "old_head": old_head or "",
    }
    if undo_extra:
        undo_payload.update(undo_extra)
    push_undo(
        conn, undo_op_type or ("amend" if amend_meta else "save"),
        payload_summary, undo_payload,
    )
    return {
        "md_text": md_text, "hop_sha": hop_sha, "delta": delta, "doc": doc,
    }


def _state_from_md(store, conn, topic_id):
    """head 分片缺失时的降级基态（D-P20 断链跳过、md 完好=最后提交点）：
    records/create_hops/overturns 取自 DB（item_hops/item_links）。"""
    md_path = store.topics_dir / f"{topic_id}.md"
    doc = parse_topic_md(md_path.read_text(encoding="utf-8"))
    rep = ReplayedChain(doc=doc)
    for found in conn.execute(
        "SELECT item_id, hop_id FROM item_hops"
        " WHERE topic_id=? ORDER BY item_id, seq_order",
        (topic_id,),
    ).fetchall():
        rep.records.setdefault(found["item_id"], []).append(found["hop_id"])
    for item_id, hops in rep.records.items():
        rep.create_hops[item_id] = hops[0]
    for link in conn.execute(
        "SELECT item_id, hop_id, origin_hop FROM item_links"
        " WHERE topic_id=? AND link_type='overturn'",
        (topic_id,),
    ).fetchall():
        if link["item_id"] in rep.records:
            rep.overturns[link["item_id"]] = (
                link["origin_hop"] or "", link["hop_id"],
            )
    return doc, rep


def _floor_next_seq_from_md(store, topic_id: str, doc) -> None:
    """重放基座套用 md frontmatter 的 next_seq 高水位（D-P30 三源之一）。"""
    try:
        md_doc = parse_topic_md(
            (store.topics_dir / f"{topic_id}.md").read_text(encoding="utf-8")
        )
    except (OSError, ValueError, UnsupportedSchemaVersion):
        return
    for track, value in md_doc.next_seq.items():
        try:
            value = int(value)
        except (TypeError, ValueError):
            continue
        doc.next_seq[track] = max(int(doc.next_seq.get(track, 0) or 0), value)


def _save_state(store, conn, topic_id):
    """主题当前态：topics 行 + own 链重放（L4 内核）。

    own 链上首个缺失跳（含 head 本身；md 完好=最后提交点）→ 返回
    (row, None, None, True) 走降级基态 + 自动新建（D-P20 断链跳过；
    引擎自身状态不得自锁为不可写）；不可解析损坏 → InvalidInput（doctor 先行）。
    """
    row = conn.execute("SELECT * FROM topics WHERE topic_id=?", (topic_id,)).fetchone()
    if row is None:
        return None, [], ReplayedChain(doc=TopicDoc(topic_id=topic_id)), False
    chain, missing, invalid = _walk_origin_chain(store, row["head_hop"], topic_id)
    if chain is None:
        if missing is not None:
            return row, None, None, True
        raise InvalidInput("主题跳链损坏或不完整，请先运行 doctor 自愈后再保存")
    rep = _replay_chain(topic_id, chain)
    # md frontmatter 的 next_seq 高水位（D-P30 三源之一）：
    # undo 后已用号永不复用——重放基座须与 md 存储的取 max
    _floor_next_seq_from_md(store, topic_id, rep.doc)
    return row, chain, rep, False


def _cas_prefix(base_sha: str, current_sha: str) -> bool:
    """base_sha 规则（D-P26）：完整 64-hex 相等或 ≥12 位且为当前值前缀。"""
    if not base_sha:
        return False
    if base_sha == current_sha:
        return True
    return len(base_sha) >= 12 and current_sha.startswith(base_sha)


def _hop_summaries_latest(conn, chain_ids, limit: int = 10) -> list:
    """own 链最近 `limit` 跳的 `{hop_id, summary}`（新→旧）；STALE_BASE 共用。"""
    latest_ids = [str(hop_id) for hop_id in (chain_ids or [])][-limit:]
    if not latest_ids:
        return []
    marks = ",".join("?" * len(latest_ids))
    rows = conn.execute(
        f"SELECT hop_id, summary FROM hops WHERE hop_id IN ({marks})",
        latest_ids,
    ).fetchall()
    summaries = {str(found["hop_id"]): str(found["summary"]) for found in rows}
    return [
        {"hop_id": hop_id, "summary": summaries.get(hop_id, "")}
        for hop_id in reversed(latest_ids)
    ]


def _stale_payload(store, conn, topic_id, row, chain, base_hop, mutations, payload):
    """STALE_BASE 载荷（D-P24）：base 后新跳、变更条目、冲突交集与可吸收标志。"""
    chain_ids = [str(loaded.hop.header.get("hop_id", "")) for loaded in chain]
    if base_hop not in chain_ids:
        raise InvalidInput(f"base_hop 不在主题首父链上: {base_hop}")
    after = chain_ids[chain_ids.index(base_hop) + 1 :]
    changed: set = set()
    if after:
        marks = ",".join("?" * len(after))
        for found in conn.execute(
            f"SELECT DISTINCT item_id FROM item_hops WHERE topic_id=? AND hop_id IN ({marks})",
            [topic_id, *after],
        ).fetchall():
            changed.add(found["item_id"])
    conflicts = sorted(_touched_items(mutations) & changed)
    base_loaded = _load_hop(store, base_hop)
    if payload.get("title") is not None or payload.get("artifacts") is not None:
        for hop_id in after:
            loaded = _load_hop(store, hop_id)
            if loaded is None or base_loaded is None:
                continue
            if (
                payload.get("title") is not None
                and str(loaded.hop.header.get("title", ""))
                != str(base_loaded.hop.header.get("title", ""))
                and "title" not in conflicts
            ):
                conflicts.append("title")
            if (
                payload.get("artifacts") is not None
                and loaded.hop.header.get("artifacts") != base_loaded.hop.header.get("artifacts")
                and "artifacts" not in conflicts
            ):
                conflicts.append("artifacts")
    conflicts = sorted(conflicts)
    return {
        "status": "STALE_BASE",
        "topic_id": topic_id,
        "current_head": row["head_hop"],
        "current_sha": row["md_sha256"],
        "hops_after_base": after,
        "changed_items": sorted(changed),
        "conflicts": conflicts,
        "auto_absorbable": not conflicts,
        "hop_summaries": _hop_summaries_latest(conn, chain_ids),
    }


def _normalize_actor(actor) -> str:
    """载荷 actor 归一化：None/空白串 → ""（防 `null` 落盘为 `"None"`）。"""
    if actor is None:
        return ""
    actor = str(actor)
    return "" if not actor.strip() else actor


def _actor_subject(actor: str) -> str:
    """actor 主体：剥离遗留 `@<model>` 后缀（D7 跨 actor amend 判别用）。"""
    return actor.split("@", 1)[0].strip()


def _normalize_model(model) -> str:
    """载荷/参数 model 归一化：非 None 且非 str → INVALID_INPUT；空白 → 缺省。"""
    if model is None:
        return ""
    if not isinstance(model, str):
        raise InvalidInput("model 必须是字符串")
    return model.strip()


# ---------- 遗留知识维兼容：未知 hop 头扩展键保留与载荷响亮拒绝 ----------

_KNOWN_HOP_HEADER_KEYS = frozenset({
    "v", "hop_id", "topic_origin", "title", "parents", "session_id",
    "created_at", "actor", "model", "summary", "next_focus", "artifacts",
    "topic_uid", "parent_oids", "origin_oids", "hop_oid",
})
_REMOVED_KNOWLEDGE_SAVE_KEYS = (
    "knowledge_mutations", "knowledge_refs", "refresh_knowledge_refs",
)


def _json_clone(value):
    return json.loads(json.dumps(value, ensure_ascii=False))


def _carry_unknown_header_keys(target: dict, *base_headers) -> None:
    """把基底 hop 头中精简版 topicdock 不管理的扩展键（如遗留 knowledge_refs）
    原样带入新 hop 头；list 类型按键值去重合并（绝不发明新键）。"""
    for base in base_headers:
        if not isinstance(base, dict):
            continue
        for key, value in base.items():
            if key in _KNOWN_HOP_HEADER_KEYS:
                continue
            if key not in target:
                target[key] = _json_clone(value)
            elif isinstance(target[key], list) and isinstance(value, list):
                for item in value:
                    if item not in target[key]:
                        target[key].append(_json_clone(item))


def _reject_removed_knowledge_save_keys(payload: dict) -> None:
    """精简版 topicdock 对已迁移知识维载荷字段的响亮拒绝（exit 7, 0 writes）。"""
    present = [key for key in _REMOVED_KNOWLEDGE_SAVE_KEYS if key in payload]
    if present:
        raise InvalidInput(
            "知识维已迁移至 knowledgedock：topicdock save 不再接受 "
            f"{', '.join(present)}；请使用 `knowledgedock` 写入知识（遗留兼容说明见 references/cli-contract.md）"
        )


def _hop_trace_header(header: dict, actor: str = "", model: str = "",
                      *, amend: bool = False) -> dict:
    """D6 跳头 actor/model 的唯一落点。

    新建跳：actor 恒写；model 非空才落键（缺省/空白不写键，老跳字节零漂移）。
    amend：model 非空才更新、缺省/空白保留原值；actor 保留调用前值（空 actor 回填
    由 amend 编排在调用前完成）。
    """
    if amend:
        if model:
            header["model"] = model
        return header
    header["actor"] = actor
    if model:
        header["model"] = model
    return header


# ---------- D8 位置无关 Merkle 身份收口 ----------

def _scan_topic_hops(store, topic_id):
    """扫描 hops_dir 中 topic_origin == topic_id 的存活分片（跳号倒序）。"""
    scanned = []
    try:
        paths = list(store.hops_dir.glob("hop-*.md"))
    except OSError:
        return scanned
    for path in paths:
        match = re.fullmatch(r"hop-(\d+)\.md", path.name)
        if match is None:
            continue
        loaded = _load_hop(store, format_hop_id(int(match.group(1))))
        if loaded is None:
            continue
        if str(loaded.hop.header.get("topic_origin", "")) != topic_id:
            continue
        scanned.append(loaded)
    scanned.sort(
        key=lambda loaded: _hop_number(str(loaded.hop.header.get("hop_id", ""))),
        reverse=True,
    )
    return scanned


def _persisted_topic_uid(store, conn, topic_id, chain=None):
    """最近一个已持久化非空 str topic_uid；断链时扫描存活分片（不派生）。"""
    if chain is None:
        row = conn.execute(
            "SELECT head_hop FROM topics WHERE topic_id=?", (topic_id,)
        ).fetchone()
        if row is None:
            chain = []
        else:
            walked, _missing, _invalid = _walk_origin_chain(
                store, row["head_hop"], topic_id
            )
            chain = walked or []
    for loaded in reversed(chain):
        uid = loaded.hop.header.get("topic_uid")
        if isinstance(uid, str) and uid:
            return uid
    for loaded in _scan_topic_hops(store, topic_id):
        uid = loaded.hop.header.get("topic_uid")
        if isinstance(uid, str) and uid:
            return uid
    return ""


def _resolve_topic_uid(store, conn, topic_id, chain):
    """D8 topic_uid 继承；整链无 uid 时按可达最早跳确定性派生。"""
    uid = _persisted_topic_uid(store, conn, topic_id, chain)
    if uid:
        return uid
    if chain:
        earliest = chain[0]
    else:
        scanned = _scan_topic_hops(store, topic_id)
        earliest = scanned[-1] if scanned else None
    if earliest is None:
        # 整链分片均不可达：无最早跳可派生，只能开新血统
        return uuid.uuid4().hex
    digest = hashlib.sha256(
        b"topicdock-topic-uid:v1\0"
        + compute_hop_oid(earliest.hop).encode("utf-8")
    ).hexdigest()
    return digest[:32]


def _finalize_hop_merkle_header(
    store, conn, topic_id, header, blocks, chain, rep, *, fresh_uid=False
):
    """D8 唯一收口：header/blocks 定型后写入 4 个位置无关 Merkle 字段。"""
    if fresh_uid:
        header["topic_uid"] = uuid.uuid4().hex
    else:
        current_uid = header.get("topic_uid")
        if not (isinstance(current_uid, str) and current_uid):
            header["topic_uid"] = _resolve_topic_uid(
                store, conn, topic_id, list(chain or [])
            )

    parents = header.get("parents")
    if not isinstance(parents, list):
        parents = []
    parent_oids = []
    for parent in parents:
        parent_loaded = _load_hop(store, str(parent))
        parent_oids.append(
            compute_hop_oid(parent_loaded.hop) if parent_loaded is not None else ""
        )
    header["parent_oids"] = parent_oids

    origin_oids = {}
    for block in blocks:
        if not block.origin:
            continue
        parsed = _parse_origin(block.origin)
        if parsed is None:
            continue
        src_topic, src_item, origin_hop = parsed
        src_uid = _persisted_topic_uid(store, conn, src_topic)
        origin_loaded = _load_hop(store, origin_hop)
        origin_oid = (
            compute_hop_oid(origin_loaded.hop)
            if origin_loaded is not None else ""
        )
        origin_oids[str(block.item_id)] = f"{src_uid}:{src_item}@{origin_oid}"
    if origin_oids:
        header["origin_oids"] = origin_oids
    else:
        header.pop("origin_oids", None)

    header["hop_oid"] = compute_hop_oid(
        HopDoc(header=header, blocks=list(blocks))
    )
    return header


def _save_new_topic(store, conn, payload, topic_id, actor, model):
    """场景 1：base_hop=null 首次建档。"""
    doc = TopicDoc(topic_id=topic_id, title=str(payload.get("title") or topic_id))
    _counters, allocate = _make_allocator(conn, topic_id, doc)
    blocks = _normalize_mutations(
        conn, topic_id, doc, ReplayedChain(doc=doc), payload.get("mutations") or [], allocate
    )
    header = _hop_trace_header({
        "v": 1, "hop_id": "H000", "topic_origin": topic_id,
        "title": doc.title, "parents": [],
        "session_id": str(payload.get("session_id", "")),
        "created_at": _utc_now(),
        "summary": str(payload.get("summary", "")),
        "next_focus": str(payload.get("next_focus", "")),
        "artifacts": _normalize_artifacts(payload.get("artifacts"), None),
    }, actor, model)
    _finalize_hop_merkle_header(
        store, conn, topic_id, header, blocks, [], ReplayedChain(doc=doc),
        fresh_uid=True,
    )
    _preflight_hop_commit(
        store, topic_id, header, blocks, ReplayedChain(doc=doc)
    )
    hop_id = allocate_hop_id(store, conn)
    header["hop_id"] = hop_id
    counts = _count_creates(blocks)
    committed = _commit_new_hop(
        store, conn, topic_id=topic_id, header=header, blocks=blocks, doc=doc,
        rep_old=ReplayedChain(doc=doc), old_head=None, old_row=None,
        payload_summary=str(payload.get("summary", "")), amend_meta=None,
    )
    base_sha = sha256_text(committed["md_text"])
    result = {
        "status": "OK", "topic_id": topic_id, "head_hop": hop_id, "base_sha": base_sha,
        "amend": False, "degraded": False, "created": counts,
        "echo": _anchor_echo(
            topic_id, hop_id, base_sha[:6], new_topic=True, amend=False,
            degraded_from=None, counts=counts,
        ),
        "conflicts": [], "overwritten": [],
    }
    return result


def _save_amend(store, conn, payload, topic_id, row, chain, rep, counters_allocate,
                model, actor):
    """amend 原地合并（D-P10/35）：先重放校验（任何载荷不相容零落盘），
    再 pending → 分片覆写 → md（提交点）→ DB 追平。"""
    head = row["head_hop"]
    head_loaded = _load_hop(store, head)
    # D8：必须在改 created_at/summary/blocks 之前基于旧态完成 uid 提取/派生
    resolved_uid = _resolve_topic_uid(store, conn, topic_id, chain)
    _counters, allocate = counters_allocate
    new_blocks = _normalize_mutations(
        conn, topic_id, rep.doc, rep, payload.get("mutations") or [], allocate
    )
    old_blocks = head_loaded.hop.blocks
    merged_blocks = _merge_amend_blocks(old_blocks, new_blocks)
    new_header = dict(head_loaded.hop.header)
    if payload.get("summary") is not None:
        new_header["summary"] = str(payload["summary"])
    if payload.get("next_focus") is not None:
        new_header["next_focus"] = str(payload["next_focus"])
    if payload.get("title"):
        new_header["title"] = str(payload["title"])  # 非空才改（空串=保持）
    new_header["artifacts"] = _normalize_artifacts(
        payload.get("artifacts"), head_loaded.hop.header.get("artifacts") or []
    )
    new_header["created_at"] = _utc_now()  # D-P10：head created_at ≡ topics.updated_at 唯一来源
    if actor and not _normalize_actor(new_header.get("actor")):
        new_header["actor"] = actor  # D7：空 actor 跳在 amend 时回填载荷 actor（防归属丢失）
    _hop_trace_header(new_header, model=model, amend=True)
    new_header["topic_uid"] = resolved_uid
    _finalize_hop_merkle_header(
        store, conn, topic_id, new_header, merged_blocks, chain, rep
    )
    hop_text = render_hop_md(HopDoc(header=new_header, blocks=merged_blocks))
    new_sha = sha256_text(hop_text)
    # 重放先行：载荷内顺序不合法 / 合并后自引用等在此收敛为 InvalidInput，磁盘零改动
    new_chain = chain[:-1] + [
        LoadedHop(hop=parse_hop_md(hop_text), sha=new_sha, path=head_loaded.path)
    ]
    try:
        rep2 = _replay_chain(topic_id, new_chain)
        floor = json.loads(row["next_seq_json"])
        if not isinstance(floor, dict):
            floor = {}
    except (ValueError, json.JSONDecodeError):
        raise InvalidInput("amend 合并后重放失败（载荷顺序或状态不合法）")
    md_text = _render_replayed_text(rep2, new_sha, floor)
    pending_path = store.root / _AMEND_PENDING_NAME
    pending_data = {"hop_id": head, "expected_sha": new_sha}
    atomic_write_text(pending_path, json.dumps(pending_data))
    old_hop_text = head_loaded.path.read_text(encoding="utf-8")
    md_path = store.topics_dir / f"{topic_id}.md"
    old_md_text = md_path.read_text(encoding="utf-8")
    atomic_write_text(head_loaded.path, hop_text)  # 步骤 ②：分片原子覆写
    atomic_write_text(md_path, md_text)  # 步骤 ③：持久化提交点
    # 步骤 ④：DB 追平（调用方统一提交）
    conn.execute(
        "UPDATE hops SET md_sha256=?, summary=?, next_focus=?, created_at=?, actor=?"
        " WHERE hop_id=?",
        (new_sha, new_header["summary"], new_header["next_focus"],
         new_header["created_at"], str(new_header.get("actor", "")), head),
    )
    conn.execute("DELETE FROM item_hops WHERE topic_id=? AND hop_id=?", (topic_id, head))
    conn.execute("DELETE FROM item_links WHERE topic_id=? AND hop_id=?", (topic_id, head))
    conn.executemany(
        "INSERT OR REPLACE INTO item_hops(topic_id, item_id, hop_id, op, seq_order)"
        " VALUES(?,?,?,?,?)",
        [r for r in rep2.item_hops_rows if r[2] == head],
    )
    conn.executemany(
        "INSERT OR REPLACE INTO item_links(topic_id, item_id, hop_id, link_type,"
        " src_topic_id, src_item_id, origin_hop) VALUES(?,?,?,?,?,?,?)",
        [r for r in rep2.item_links_rows if r[2] == head],
    )
    conn.execute(
        "UPDATE topics SET title=?, head_hop=?, updated_at=?, last_actor=?, next_focus=?,"
        " next_seq_json=?, md_sha256=? WHERE topic_id=?",
        (
            rep2.doc.title, head, new_header["created_at"],
            str(new_header.get("actor", "")), str(new_header["next_focus"]),
            json.dumps(rep2.doc.next_seq, ensure_ascii=False, sort_keys=True),
            sha256_text(md_text), topic_id,
        ),
    )
    refresh_match_index(conn, topic_id, rep2.doc, sha256_text(md_text))
    undo_payload = {
        "pre_files": {str(md_path): old_md_text, str(head_loaded.path): old_hop_text},
        "post_hashes": {
            str(md_path): sha256_text(md_text), str(head_loaded.path): new_sha,
        },
        "old_row": _save_row_dict(row), "created": [], "new_hop": head,
        "amend": True, "old_head": head, "old_hop_sha": head_loaded.sha,
    }
    push_undo(
        conn, "amend", str(payload.get("summary", "")), undo_payload,
    )
    old_creating = {b.item_id for b in old_blocks if _creating_op(b)}  # 全部建条目型块（N3）
    counts = _count_creates(merged_blocks, old_creating)  # 合并后净新增（口径与实际落盘一致）
    base_sha = sha256_text(md_text)
    result = {
        "status": "OK", "topic_id": topic_id, "head_hop": head, "base_sha": base_sha,
        "amend": True, "degraded": False, "created": counts,
        "echo": _anchor_echo(
            topic_id, head, base_sha[:6], new_topic=False, amend=True,
            degraded_from=None, counts=counts,
        ),
        "conflicts": [], "overwritten": [],
        "_deferred": [pending_path],
    }
    return result


def _save_fork(store, conn, payload, topic_id, row, chain, rep, base_hop, fork_as,
               actor, model):
    """--fork-as 分叉（D-P25）：源=base_hop 态，新主题首跳 parents=[base_hop]。"""
    chain_ids = [str(loaded.hop.header.get("hop_id", "")) for loaded in chain]
    prefix = chain[: chain_ids.index(base_hop) + 1]
    rep_base = rep if base_hop == row["head_hop"] else _replay_chain(topic_id, prefix)
    base_header = prefix[-1].hop.header
    inherit_blocks = []
    for track in _TRACKS:
        for item in rep_base.doc.items.get(track, []):
            inherit_blocks.append(
                HopBlock(
                    item_id=item.item_id, op="inherit", status=item.evidence_status,
                    a_state=item.a_state if track == "A" else None,
                    origin=(
                        f"{topic_id}:{item.item_id}@"
                        f"{rep_base.create_hops.get(item.item_id, '')}"
                    ),
                    fields=_item_fields_snapshot(item),
                )
            )
    draft = TopicDoc(topic_id=fork_as)
    draft_ctx = ApplyContext(hop_id="H000", new_seq={})
    for block in inherit_blocks:
        apply_hop_block(draft, block, draft_ctx)
    _counters, allocate = _make_allocator(conn, fork_as, draft)
    mutation_blocks = _normalize_mutations(
        conn, fork_as, draft, rep_base, payload.get("mutations") or [], allocate
    )
    blocks = inherit_blocks + mutation_blocks
    title = (
        str(payload["title"]) if payload.get("title")
        else str(base_header.get("title", ""))  # 非空才改（空串=继承）
    )
    header = _hop_trace_header({
        "v": 1, "hop_id": "H000", "topic_origin": fork_as, "title": title,
        "parents": [base_hop], "session_id": str(payload.get("session_id", "")),
        "created_at": _utc_now(),
        "summary": str(payload.get("summary", "")),
        "next_focus": str(payload.get("next_focus", "")),
        "artifacts": _normalize_artifacts(
            payload.get("artifacts"), base_header.get("artifacts") or []
        ),
    }, actor, model)
    _carry_unknown_header_keys(header, base_header)
    _finalize_hop_merkle_header(
        store, conn, fork_as, header, blocks, [], rep_base, fresh_uid=True
    )
    _preflight_hop_commit(
        store, fork_as, header, blocks,
        ReplayedChain(doc=TopicDoc(topic_id=fork_as, title=title)),
    )
    hop_id = allocate_hop_id(store, conn)
    header["hop_id"] = hop_id
    doc = TopicDoc(topic_id=fork_as, title=title)
    counts = _count_creates(mutation_blocks)
    committed = _commit_new_hop(
        store, conn, topic_id=fork_as, header=header, blocks=blocks, doc=doc,
        rep_old=ReplayedChain(doc=doc), old_head=None, old_row=None,
        payload_summary=str(payload.get("summary", "")), amend_meta=None,
    )
    refresh_ref_counts(conn, [base_hop])  # base_hop ref +1 自动封板
    base_sha = sha256_text(committed["md_text"])
    result = {
        "status": "OK", "topic_id": fork_as, "head_hop": hop_id, "base_sha": base_sha,
        "amend": False, "degraded": False, "created": counts, "fork_from": topic_id,
        "fork_base": base_hop,
        "echo": _anchor_echo(
            fork_as, hop_id, base_sha[:6], new_topic=True, amend=False,
            degraded_from=None, counts=counts,
        ),
        "conflicts": [], "overwritten": [],
    }
    return result


def _similar_topics_hint(conn, payload, topic_id):
    """新建主题时的 similar_topics 覆盖率提示（fail-open：异常返回 None 省略键）。"""
    try:
        title = str(payload.get("title") or topic_id)  # 与 _save_new_topic 同口径
        return [
            entry
            for entry in similar_topics(conn, title)
            if entry["topic_id"] != topic_id
        ]
    except Exception:
        return None


# ---------- save 载荷白名单（P5：校验钉在 _save_locked 入口，先于分支树） ----------

_SAVE_TOP_KEYS = frozenset({
    "topic_id", "title", "base_hop", "base_sha", "session_id", "actor",
    "model", "summary", "next_focus", "parent_hops", "mutations", "artifacts",
})
_MUTATION_COMMON_KEYS = frozenset({
    "op", "statement", "basis", "rationale", "evidence_detail",
    "review_cond", "evidence_status",
})
_MUTATION_OP_KEYS = {
    "create": _MUTATION_COMMON_KEYS | {"track", "state"},
    "update": _MUTATION_COMMON_KEYS | {"item_id", "state"},
    "overturn": _MUTATION_COMMON_KEYS | {"from_item"},
    "resolve": _MUTATION_COMMON_KEYS | {"from_item", "into_track"},
    "fold": _MUTATION_COMMON_KEYS | {"from_items"},
    "retract": frozenset({"op", "item_id"}),
}


def _validate_state_track(index: int, mutation: dict) -> None:
    """state 仅 A 轨 create/update 合法；非 A 轨携带 → INVALID_INPUT。

    update 的轨道按 item_id 前缀判定（条目 id 首字符即轨道）；轨道未知
    （create track 非法 / update item_id 畸形）时交由既有校验报错。
    """
    op = mutation.get("op")
    if op == "create":
        track = mutation.get("track")
        if track != "A" and track in _TRACKS:
            raise InvalidInput(
                f"mutations[{index}]（op=create）state 仅 A 轨合法: track={track!r}"
            )
    elif op == "update":
        item_id = str(mutation.get("item_id", ""))
        if _ITEM_ID_RE.fullmatch(item_id) and _track_of(item_id) != "A":
            raise InvalidInput(
                f"mutations[{index}]（op=update）state 仅 A 轨合法: item_id={item_id}"
            )


def _validate_save_whitelist(payload: dict) -> None:
    """save 载荷白名单校验：顶层键与 mutation 键按 op 精确收紧。

    校验点钉在 _save_locked 入口、分支树（新建主题 / --fork-as /
    --force-merge / STALE_BASE 早退）之前，保证全路径生效。未知键 →
    INVALID_INPUT，错误信息列出全部未知键名；类型不符的载荷交由既有校验。
    """
    unknown = sorted(set(payload) - _SAVE_TOP_KEYS)
    if unknown:
        raise InvalidInput(f"载荷未知字段: {', '.join(unknown)}")
    mutations = payload.get("mutations")
    if not isinstance(mutations, list):
        return
    for index, mutation in enumerate(mutations):
        if not isinstance(mutation, dict):
            continue
        op = mutation.get("op")
        allowed = _MUTATION_OP_KEYS.get(op) if isinstance(op, str) else None
        if allowed is None:
            continue
        unknown = sorted(set(mutation) - allowed)
        if unknown:
            raise InvalidInput(
                f"mutations[{index}]（op={op}）未知字段: {', '.join(unknown)}"
            )
        if "state" in mutation:
            _validate_state_track(index, mutation)


def _save_locked(store, conn, payload, amend, fork_as, force_merge):
    _reject_removed_knowledge_save_keys(payload)  # 迁移字段响亮拒绝（exit 7, 0 writes）
    _validate_save_whitelist(payload)  # P5 白名单：先于全部分支树（含 STALE 早退）
    actor = _normalize_actor(payload.get("actor"))
    model = _normalize_model(payload.get("model"))
    topic_id = str(payload.get("topic_id", ""))
    if not _TOPIC_ID_RE.fullmatch(topic_id):
        raise InvalidInput(f"topic_id 非法: {topic_id!r}")
    if fork_as is not None:
        if not _TOPIC_ID_RE.fullmatch(fork_as):
            raise InvalidInput(f"--fork-as 新主题 id 非法: {fork_as!r}")
        if amend or force_merge:
            raise InvalidInput("--fork-as 与 --amend/--force-merge 组合一律非法")
        if (
            conn.execute("SELECT 1 FROM topics WHERE topic_id=?", (fork_as,)).fetchone()
            is not None
        ):
            raise InvalidInput(f"新主题已存在: {fork_as}")
        if (store.topics_dir / f"{fork_as}.md").exists():
            raise InvalidInput(f"新主题 md 已存在: {fork_as}.md")
    base_hop = payload.get("base_hop") or None
    if base_hop is not None and not re.fullmatch(r"H\d+", str(base_hop)):
        raise InvalidInput(f"base_hop 非法: {base_hop!r}")
    base_hop = str(base_hop) if base_hop else None
    base_sha = str(payload.get("base_sha") or "")
    mutations = payload.get("mutations") or []
    if not isinstance(mutations, list):
        raise InvalidInput("mutations 必须是数组")
    session_id = str(payload.get("session_id", ""))
    parent_hops = payload.get("parent_hops")
    if parent_hops is not None:
        if not isinstance(parent_hops, list):
            raise InvalidInput("parent_hops 必须是数组")
        expected = [base_hop] if base_hop else []
        if [str(p) for p in parent_hops] != expected:
            raise InvalidInput("parent_hops 仅允许等于 [base_hop]")

    row, chain, rep, head_missing = _save_state(store, conn, topic_id)

    if row is None:
        if fork_as is not None:
            raise TopicNotFoundError(f"源主题不存在: {topic_id}")
        if base_hop is not None:
            raise TopicNotFoundError(f"主题不存在: {topic_id}")
        similar = _similar_topics_hint(conn, payload, topic_id)  # 写路径前计算，fail-open
        result = _save_new_topic(store, conn, payload, topic_id, actor, model)
        if similar is not None:
            result["similar_topics"] = similar
        return result

    head = row["head_hop"]
    if head_missing:
        # head 分片缺失（断链跳过）：md=最后提交点 → 降级基态 + 自动新建下一跳
        _fallback_doc, rep = _state_from_md(store, conn, topic_id)
        chain = []
    chain_ids = [str(loaded.hop.header.get("hop_id", "")) for loaded in chain]
    if base_hop is None:
        raise InvalidInput("非新建主题的载荷必须携带 base_hop")
    if head_missing:
        if base_hop != head:
            raise InvalidInput(f"head 分片缺失时 base_hop 必须为当前 head: {base_hop}")
    elif base_hop not in chain_ids:
        raise InvalidInput(f"base_hop 不在主题首父链上: {base_hop}")

    if fork_as is not None:
        if head_missing:
            # 链上缺失 → INVALID_INPUT（7）而非 ValueError 抢跑（D-P25）
            raise InvalidInput("head 分片缺失时暂不支持分叉（请先恢复或重建该跳）")
        if base_hop == head and not _cas_prefix(base_sha, row["md_sha256"]):
            raise StaleBase(_stale_payload(
                store, conn, topic_id, row, chain, base_hop, mutations, payload
            ))
        return _save_fork(
            store, conn, payload, topic_id, row, chain, rep, base_hop, fork_as,
            actor, model,
        )

    if base_hop != head:
        if force_merge:
            return _save_force_merge(
                store, conn, payload, topic_id, row, chain, rep, base_hop, mutations,
                actor, model,
            )
        raise StaleBase(_stale_payload(
            store, conn, topic_id, row, chain, base_hop, mutations, payload
        ))
    if not _cas_prefix(base_sha, row["md_sha256"]):
        # 同 head 失配 = head 原地变化（amend），无「base 后新跳」可查——
        # 自动吸收会静默覆盖另一窗口的 amend，保守判不可吸收（5C）；
        # --force-merge 以当前 head 为基重放（最后写入胜）。
        if force_merge:
            return _save_force_merge(
                store, conn, payload, topic_id, row, chain, rep, head, mutations,
                actor, model,
            )
        raise StaleBase({
            "status": "STALE_BASE", "topic_id": topic_id, "current_head": head,
            "current_sha": row["md_sha256"], "hops_after_base": [],
            "changed_items": [], "conflicts": [],
            "auto_absorbable": False, "reason": "BASE_SHA_MISMATCH_HEAD",
            "hop_summaries": _hop_summaries_latest(conn, chain_ids),
        })

    if amend:
        head_loaded = _load_hop(store, head)
        head_actor = _normalize_actor(
            head_loaded.hop.header.get("actor") if head_loaded is not None else None
        )
        # D7：新旧 actor 均非空且主体（剥离遗留 @model）不等 → 视同切换角色，降级新建
        actor_changed = bool(
            head_actor and actor
            and _actor_subject(head_actor) != _actor_subject(actor)
        )
        # D8 发布即封板：head 的权威 oid 已封板或台账损坏 → 一律失败关闭降级新建
        published_oids, ledger_corrupt = read_published_oids(store)
        head_published = False
        if head_loaded is not None and not ledger_corrupt:
            try:
                head_published = compute_hop_oid(head_loaded.hop) in published_oids
            except ValueError:
                head_published = False
        amend_ok = (
            head_loaded is not None
            and not head_missing  # own 链有祖先缺失时 amend 只重放残缺链——禁止，降级新建
            and session_id
            and str(head_loaded.hop.header.get("session_id", "")) == session_id
            and live_refs(conn, head) == 1
            and not actor_changed
            and not (ledger_corrupt or head_published)
        )
        if amend_ok:
            return _save_amend(
                store, conn, payload, topic_id, row, chain, rep,
                _make_allocator(conn, topic_id, rep.doc), model, actor,
            )
        # 封板/session 失配/head 缺失 → 自动降级新建下一跳（场景 2B）
        degraded_from = head
    else:
        # head 分片缺失同样走降级新建（D-P20 复审 #9）
        degraded_from = head if head_missing else None

    _counters, allocate = _make_allocator(conn, topic_id, rep.doc)
    blocks = _normalize_mutations(conn, topic_id, rep.doc, rep, mutations, allocate)
    base_header = chain[-1].hop.header if chain else {}
    if chain:
        artifacts_base = base_header.get("artifacts") or []
    else:
        # head 缺失降级：artifacts 继承回退为解析 md ## 3.（D-P20 复审 #9）
        artifacts_base = [
            {"name": name, "path": path, "note": note or ""}
            for name, path, note in rep.doc.artifacts
        ]
    payload_title = payload.get("title")
    header = _hop_trace_header({
        "v": 1, "hop_id": "H000", "topic_origin": topic_id,
        "title": str(payload_title) if payload_title
        else str(rep.doc.title or topic_id),  # 非空才改
        "parents": [head],
        "session_id": session_id, "created_at": _utc_now(),
        "summary": str(payload.get("summary", "")),
        "next_focus": str(payload.get("next_focus", "")),
        "artifacts": _normalize_artifacts(payload.get("artifacts"), artifacts_base),
    }, actor, model)
    _carry_unknown_header_keys(header, base_header)
    _finalize_hop_merkle_header(
        store, conn, topic_id, header, blocks, chain or [], rep
    )
    _preflight_hop_commit(store, topic_id, header, blocks, rep)
    hop_id = allocate_hop_id(store, conn)
    header["hop_id"] = hop_id
    counts = _count_creates(blocks)
    committed = _commit_new_hop(
        store, conn, topic_id=topic_id, header=header, blocks=blocks, doc=rep.doc,
        rep_old=rep, old_head=head, old_row=_save_row_dict(row),
        payload_summary=str(payload.get("summary", "")), amend_meta=None,
        degraded_from=degraded_from,
    )
    base_sha = sha256_text(committed["md_text"])
    result = {
        "status": "OK", "topic_id": topic_id, "head_hop": hop_id, "base_sha": base_sha,
        "amend": False, "degraded": degraded_from is not None,
        "created": counts,
        "echo": _anchor_echo(
            topic_id, hop_id, base_sha[:6], new_topic=False, amend=False,
            degraded_from=degraded_from, counts=counts,
        ),
        "conflicts": [], "overwritten": [],
    }
    return result


def _save_force_merge(store, conn, payload, topic_id, row, chain, rep, base_hop,
                      mutations, actor, model):
    """--force-merge（D-P24）：以当前 head 为基重放（最后写入胜）。

    载荷引用已消失条目 → INVALID_INPUT + 清单；同载荷刚分配的新号
    不属于「既有引用」不判 vanished；overwritten[] = {item_id, by_hop}。
    """
    _counters, allocate = _make_allocator(conn, topic_id, rep.doc)
    touched = _touched_items(mutations)
    try:
        blocks = _normalize_mutations(
            conn, topic_id, rep.doc, rep, mutations, allocate
        )
    except ItemNotFoundError:
        # 引用已消失条目（D-P24）：INVALID_INPUT + 清单，不静默丢弃
        vanished = sorted(
            item_id for item_id in touched if _find_item(rep.doc, item_id) is None
        )
        raise InvalidInput(
            {"detail": "载荷引用的条目已消失", "vanished_items": vanished}
        )
    payload_created = {b.item_id for b in blocks if _creating_op(b)}
    existing_refs = touched - payload_created
    vanished = sorted(
        item_id for item_id in existing_refs if _find_item(rep.doc, item_id) is None
    )
    if vanished:
        raise InvalidInput(
            {"detail": "载荷引用的条目已消失", "vanished_items": vanished}
        )
    overwritten: list = []
    if chain:
        chain_ids = [str(loaded.hop.header.get("hop_id", "")) for loaded in chain]
        if base_hop in chain_ids:
            after = chain_ids[chain_ids.index(base_hop) + 1 :]
            if after:
                marks = ",".join("?" * len(after))
                for found in conn.execute(
                    f"SELECT item_id, hop_id FROM item_hops"
                    f" WHERE topic_id=? AND hop_id IN ({marks}) ORDER BY seq_order",
                    [topic_id, *after],
                ).fetchall():
                    if found["item_id"] in existing_refs:
                        overwritten.append(
                            {"item_id": found["item_id"], "by_hop": found["hop_id"]}
                        )
                seen = set()
                overwritten = [
                    entry for entry in overwritten
                    if not (entry["item_id"] in seen or seen.add(entry["item_id"]))
                ]
    head_loaded = _load_hop(store, row["head_hop"])
    if head_loaded is not None:
        head_header = head_loaded.hop.header
    elif chain:
        head_header = chain[-1].hop.header
    else:
        head_header = {}
    if chain:
        artifacts_base = chain[-1].hop.header.get("artifacts") or []
    else:
        # head 缺失降级：artifacts 继承回退为解析 md ## 3.（与普通降级路径同口径）
        artifacts_base = [
            {"name": name, "path": path, "note": note or ""}
            for name, path, note in rep.doc.artifacts
        ]
    header = _hop_trace_header({
        "v": 1, "hop_id": "H000", "topic_origin": topic_id,
        "title": str(payload["title"]) if payload.get("title")
        else str(rep.doc.title or topic_id),
        "parents": [row["head_hop"]],
        "session_id": str(payload.get("session_id", "")),
        "created_at": _utc_now(),
        "summary": str(payload.get("summary", "")),
        "next_focus": str(payload.get("next_focus", "")),
        "artifacts": _normalize_artifacts(
            payload.get("artifacts"), artifacts_base
        ),
    }, actor, model)
    _carry_unknown_header_keys(header, head_header)
    _finalize_hop_merkle_header(
        store, conn, topic_id, header, blocks, chain or [], rep
    )
    _preflight_hop_commit(store, topic_id, header, blocks, rep)
    hop_id = allocate_hop_id(store, conn)
    header["hop_id"] = hop_id
    counts = _count_creates(blocks)
    committed = _commit_new_hop(
        store, conn, topic_id=topic_id, header=header, blocks=blocks, doc=rep.doc,
        rep_old=rep, old_head=row["head_hop"], old_row=_save_row_dict(row),
        payload_summary=str(payload.get("summary", "")), amend_meta=None,
    )
    base_sha = sha256_text(committed["md_text"])
    result = {
        "status": "OK", "topic_id": topic_id, "head_hop": hop_id, "base_sha": base_sha,
        "amend": False, "degraded": False, "created": counts,
        "echo": _anchor_echo(
            topic_id, hop_id, base_sha[:6], new_topic=False, amend=False,
            degraded_from=None, counts=counts,
        ),
        "conflicts": [], "overwritten": overwritten,
    }
    return result


def cmd_save(args) -> tuple[dict, int]:
    """`topicdock save --stdin | --json-file [--amend] [--fork-as] [--force-merge]`。"""
    payload = _read_save_payload(args)
    _reject_removed_knowledge_save_keys(payload)  # 0 写盘：先于 store 定位与自愈
    start_dir = Path(args.workspace) if getattr(args, "workspace", None) else None
    store = resolve_store(start_dir, getattr(args, "store_dir", None))
    if store is None or not _is_initialized_store(store.root):
        return (
            {
                "status": "UNINITIALIZED_STORE", "default_global": "~/.topicdock",
                "workspace_local": str(Path.cwd() / ".topicdock"),
            },
            EXIT_UNINITIALIZED_STORE,
        )
    deferred: list = []
    record_spec: dict = {}
    with store.exclusive_lock():
        conn, _heal = ensure_store_healthy(store)
        assert_no_stuck_tombstone_pending(store)
        try:
            result = _save_locked(
                store, conn, payload,
                bool(getattr(args, "amend", False)),
                getattr(args, "fork_as", None),
                bool(getattr(args, "force_merge", False)),
            )
            deferred = result.pop("_deferred", [])
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        # pending 记录的删除须在锁内：防止与并发命令的 pending 记录互删
        for path in deferred:
            path.unlink(missing_ok=True)
        try:
            record_spec = _record_spec_from_save(conn, payload, result)
        except BaseException:
            record_spec = {}
    if record_spec:
        _record_session_watermark(store, **record_spec)
    return result, EXIT_OK


def _read_save_payload(args) -> dict:
    if getattr(args, "stdin", False):
        try:
            text = sys.stdin.read()
        except (OSError, UnicodeDecodeError) as exc:
            raise InvalidInput(f"标准输入不可读: {exc}")
    elif getattr(args, "json_file", None):
        try:
            text = Path(args.json_file).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise InvalidInput(f"载荷文件不可读: {args.json_file}")
    else:
        raise InvalidInput("save 需要 --stdin 或 --json-file 提供载荷")
    try:
        payload = json.loads(text)
    except ValueError:
        raise InvalidInput("载荷不是合法 JSON")
    if not isinstance(payload, dict):
        raise InvalidInput("载荷必须是 JSON 对象")
    return payload


# ---------- DAG 写路径命令（merge / delete / undo / doctor） ----------
"""M7：merge 双父合流、delete 两阶段级联、undo journal 绝对还原、doctor 巡检。"""


def _artifacts_union(*snapshots: list) -> list:
    """双亲快照按 path 保序去重并集（先到优先，D-P33 merge 流转）。"""
    seen: set = set()
    out: list = []
    for snapshot in snapshots:
        for entry in snapshot or []:
            key = str(entry.get("path", ""))
            if key in seen:
                continue
            seen.add(key)
            out.append(
                {
                    "name": str(entry.get("name", "")),
                    "path": key,
                    "note": str(entry.get("note", "") or ""),
                }
            )
    return out


def _merge_payload(store, conn, args) -> dict:
    """merge 的载入与四步合流（M7 提交序：hop 文件 → dst md → DB → src.md 延后删）。"""
    src_id = str(getattr(args, "src", ""))
    dst_id = str(getattr(args, "dst", ""))
    if not _TOPIC_ID_RE.fullmatch(src_id) or not _TOPIC_ID_RE.fullmatch(dst_id):
        raise InvalidInput(f"merge 参数非法: {src_id!r} {dst_id!r}")
    if src_id == dst_id:
        raise InvalidInput("merge 源与目标不能相同")
    src_row = conn.execute(
        "SELECT * FROM topics WHERE topic_id=?", (src_id,)
    ).fetchone()
    dst_row = conn.execute(
        "SELECT * FROM topics WHERE topic_id=?", (dst_id,)
    ).fetchone()
    if src_row is None:
        raise TopicNotFoundError(f"源主题不存在: {src_id}")
    if dst_row is None:
        raise TopicNotFoundError(f"目标主题不存在: {dst_id}")

    chain_src, src_missing, src_invalid = _walk_origin_chain(
        store, src_row["head_hop"], src_id
    )
    if chain_src is None:
        raise InvalidInput("源主题跳链损坏或不完整，请先运行 doctor 自愈")
    rep_src = _replay_chain(src_id, chain_src)
    chain_dst, dst_missing, dst_invalid = _walk_origin_chain(
        store, dst_row["head_hop"], dst_id
    )
    if chain_dst is None:
        raise InvalidInput("目标主题跳链损坏或不完整，请先运行 doctor 自愈")
    rep_dst = _replay_chain(dst_id, chain_dst)
    _floor_next_seq_from_md(store, dst_id, rep_dst.doc)  # md 高水位（撤号不复用）

    _counters, allocate = _make_allocator(conn, dst_id, rep_dst.doc)
    inherit_blocks = []
    for track in _TRACKS:
        for item in rep_src.doc.items.get(track, []):
            inherit_blocks.append(
                HopBlock(
                    item_id=f"{track}{allocate(track)}", op="inherit",
                    status=item.evidence_status,
                    a_state=item.a_state if track == "A" else None,
                    origin=(
                        f"{src_id}:{item.item_id}@"
                        f"{rep_src.create_hops.get(item.item_id, '')}"
                    ),
                    fields=_item_fields_snapshot(item),
                )
            )

    hop_id = allocate_hop_id(store, conn)
    summary = str(getattr(args, "summary", "") or f"并入 {src_id}")
    actor = _normalize_actor(getattr(args, "actor", None))
    model = _normalize_model(getattr(args, "model", None))
    header = _hop_trace_header({
        "v": 1, "hop_id": hop_id, "topic_origin": dst_id,
        "title": str(dst_row["title"]),  # title 取 dst（D-P33）
        "parents": [dst_row["head_hop"], src_row["head_hop"]],
        "session_id": str(getattr(args, "session_id", "") or ""),
        "created_at": _utc_now(),
        "summary": summary,
        "next_focus": str(getattr(args, "next_focus", "") or ""),
        "artifacts": _artifacts_union(  # 双亲最新跳快照按 path 保序去重并集
            chain_dst[-1].hop.header.get("artifacts") or [],
            chain_src[-1].hop.header.get("artifacts") or [],
        ),
    }, actor, model)
    _carry_unknown_header_keys(
        header, chain_dst[-1].hop.header, chain_src[-1].hop.header
    )
    _finalize_hop_merkle_header(
        store, conn, dst_id, header, inherit_blocks, chain_dst, rep_dst
    )
    src_md_path = store.topics_dir / f"{src_id}.md"
    pre_dst_md = (store.topics_dir / f"{dst_id}.md").read_text(encoding="utf-8")
    committed = _commit_new_hop(
        store, conn, topic_id=dst_id, header=header, blocks=inherit_blocks,
        doc=rep_dst.doc, rep_old=rep_dst, old_head=dst_row["head_hop"],
        old_row=_save_row_dict(dst_row), payload_summary=summary,
        amend_meta=None, undo_op_type="merge",
        undo_extra={
            "pre_files": {
                str(store.topics_dir / f"{dst_id}.md"): pre_dst_md,
                str(src_md_path): src_md_path.read_text(encoding="utf-8"),
            },
            "merged_from": src_id,
        },
    )
    # src 行删除（DB 同事务）；src 派生行保留（trace 递归依赖，复审 #8）
    conn.execute("DELETE FROM topics WHERE topic_id=?", (src_id,))
    delete_match_index(conn, [src_id])
    refresh_ref_counts(conn, [hop_id, src_row["head_hop"]])
    return {
        "status": "OK", "topic_id": dst_id, "dst_topic_id": dst_id,
        "head_hop": hop_id, "base_sha": sha256_text(committed["md_text"]),
        "merged_items": _count_creates(inherit_blocks), "merged_from": src_id,
        "echo": _anchor_echo(
            dst_id, hop_id, sha256_text(committed["md_text"])[:6],
            new_topic=False, amend=False, degraded_from=None,
            counts=_count_creates(inherit_blocks),
        ),
        "_deferred": [src_md_path],
    }


def _parse_delete_expression(conn, expr: str, keep_mode: bool) -> list:
    """`2,4~6`（列表/区间）或 `keep 1,3`（补集）→ 主题 id 列表（按 list 同序）。"""
    rows = _list_topic_rows(conn)
    if keep_mode:
        raw = expr.strip()
        if not raw:
            raise InvalidInput("keep 表达式为空")
        keep_indices = set()
        for chunk in raw.split(","):
            chunk = chunk.strip()
            if not chunk or not chunk.isdigit():
                raise InvalidInput(f"keep 表达式序号非法: {chunk!r}")
            keep_indices.add(int(chunk))
        total = len(rows)
        for index in keep_indices:
            if index < 1 or index > total:
                raise InvalidInput(f"keep 表达式序号超出范围: {index}")
        ids = [
            row["topic_id"] for index, row in enumerate(rows, start=1)
            if index not in keep_indices
        ]
    else:
        raw = expr.strip()
        if not raw:
            raise InvalidInput("删除表达式为空")
        indices = set()
        for chunk in raw.split(","):
            chunk = chunk.strip()
            match = re.fullmatch(r"(\d+)~(\d+)", chunk)
            if match:
                lo, hi = int(match.group(1)), int(match.group(2))
                if lo > hi:
                    lo, hi = hi, lo
                indices.update(range(lo, hi + 1))
            elif chunk.isdigit():
                indices.add(int(chunk))
            else:
                raise InvalidInput(f"删除表达式序号非法: {chunk!r}")
        total = len(rows)
        for index in indices:
            if index < 1 or index > total:
                raise InvalidInput(f"序号超出主题列表范围: {index}")
        ids = [rows[index - 1]["topic_id"] for index in sorted(indices)]
    if not ids:
        raise InvalidInput("表达式解析结果为空主题集")
    return ids


def _delete_payload(store, conn, args) -> dict:
    """delete 预览/执行两模式（无 --yes 或 --dry-run → 预览；--yes 且无 --dry-run → 执行）。

    --yes 走显式 topic_id 列表（--dry-run 时同样先解析再预览）；预览表达式走
    `2,4~6` / `keep 1,3` 序号语义。
    """
    expr = str(getattr(args, "expr", "") or "")
    execute = bool(getattr(args, "yes", False)) and not bool(
        getattr(args, "dry_run", False)
    )
    if getattr(args, "yes", False):
        ids = [part.strip() for part in expr.split(",") if part.strip()]
        if not ids:
            raise InvalidInput("--yes 需要显式 topic_id 列表")
        for topic_id in ids:
            if not _TOPIC_ID_RE.fullmatch(topic_id):
                raise InvalidInput(f"topic_id 非法: {topic_id!r}")
            if conn.execute(
                "SELECT 1 FROM topics WHERE topic_id=?", (topic_id,)
            ).fetchone() is None:
                raise TopicNotFoundError(f"主题不存在: {topic_id}")
    else:
        keep_mode = expr.startswith("keep ")
        body = expr[len("keep ") :].strip() if keep_mode else expr
        ids = _parse_delete_expression(conn, body, keep_mode)
    plan = plan_cascade(conn, store, ids)
    missing_hops = [
        hop_id for hop_id in plan.dead_hops
        if not (store.hops_dir / hop_file_name(hop_id)).is_file()
    ]
    if not execute:
        titles = {
            row["topic_id"]: row["title"]
            for row in conn.execute("SELECT topic_id, title FROM topics")
        }
        return {
            "status": "OK",
            "topics": [
                {"topic_id": topic_id, "title": titles.get(topic_id, "")}
                for topic_id in ids
            ],
            "exclusive_hops": len(plan.dead_hops),
            "missing_hops": len(missing_hops),
        }
    apply_cascade(conn, plan)
    pre_files = dict(plan.pre_files)
    created: list = []
    tombstone_oids: list = []
    # 封板台账损坏不阻塞删除（D7a 保守写墓碑；undo 侧恒拦截）
    published, published_corrupt = read_published_oids(store)
    ledger = read_tombstone_ledger_strict(store)
    expected_ledger_sha = file_sha256(store.tombstones_path)
    if published or published_corrupt:
        needs_ledger = False
        for topic_id in ids:
            head = plan.topic_heads.get(topic_id, "")
            reachable = _reachable_hops(store, head) if head else None
            if not reachable:
                continue  # 收窄边界①：Topic 跳链不可达仍跳过写墓碑
            covered: list = []
            for loaded in reachable.values():
                try:
                    covered.append(compute_hop_oid(loaded.hop))
                except ValueError:
                    continue
            if not published_corrupt and not any(oid in published for oid in covered):
                continue
            if not needs_ledger:
                _snapshot_tombstone_ledger(store, pre_files, created)
                needs_ledger = True
            head_loaded = reachable.get(head)
            head_oid = ""
            if head_loaded is not None:
                try:
                    head_oid = compute_hop_oid(head_loaded.hop)
                except ValueError:
                    head_oid = ""
            entry = {
                "kind": "topic",
                "slug": topic_id,
                "deleted_at": _utc_now(),
                "max_rev_seq": 0,
                "last_rev_oid": head_oid,
                "covered_oids": list(dict.fromkeys(covered)),
                "absorbed_uids": [],
                "merged_into_uid": "",
            }
            ledger[topic_id] = _merge_tombstone_entry(ledger.get(topic_id), entry)
            tombstone_oids.append(_tombstone_oid("topic", topic_id, head_oid))
    undo_payload = {
        "pre_files": pre_files, "post_hashes": {},
        "created": created, "topic_ids": ids,
    }
    if tombstone_oids:
        undo_payload["tombstone_oids"] = tombstone_oids
    deferred = []
    for topic_id in ids:
        md_path = store.topics_dir / f"{topic_id}.md"
        if md_path.is_file():
            deferred.append(md_path)
    for hop_id in plan.dead_hops:
        hop_path = store.hops_dir / hop_file_name(hop_id)
        if hop_path.is_file():
            deferred.append(hop_path)
    pending = None
    if tombstone_oids:
        pending = {
            "v": _TOMBSTONE_PENDING_VERSION,
            "op": "delete",
            "topic_ids": ids,
            "ledger": ledger,
            "expected_ledger_sha": expected_ledger_sha,
            "target_ledger_sha": sha256_text(serialize_tombstones_ledger(ledger)),
            "deferred": [
                {
                    "path": _pending_rel_path(store, path),
                    "expected_sha": file_sha256(path),
                }
                for path in deferred
            ],
        }
        write_tombstone_pending(store, pending)
    push_undo(
        conn, "delete", f"删除 {len(ids)} 个主题", undo_payload,
    )
    result = {
        "status": "OK", "deleted": ids, "exclusive_hops": len(plan.dead_hops),
        "missing_hops": len(missing_hops),
    }
    if pending is not None:
        result["_pending"] = pending
    else:
        result["_deferred"] = deferred
    return result


def _undo_child_block_check(conn, hops_to_remove: set) -> None:
    """「无新增存活子跳引用」恒强制（D-P27）：待移除跳有外部子跳 → UNDO_BLOCKED。"""
    for hop_id in hops_to_remove:
        marks = ",".join("?" * len(hops_to_remove))
        for row in conn.execute(
            f"SELECT child_hop FROM hop_edges WHERE parent_hop=?"
            + (f" AND child_hop NOT IN ({marks})" if hops_to_remove else ""),
            [hop_id, *hops_to_remove],
        ).fetchall():
            raise InvalidInput(
                {
                    "detail": "UNDO_BLOCKED：跳存在后续存活子跳引用",
                    "blocked_hop": hop_id, "child_hop": row["child_hop"],
                }
            )


def _undo_published_block_check(store, payload: dict) -> None:
    """封板台账恒强制（D8，与子跳引用同级，`--force` 不绕过）。

    台账损坏 → 一切 undo 恒拦截（含无 `new_hop` 的 delete 型栈项）；
    目标跳仍在且权威 `compute_hop_oid` 命中台账 → 恒拦截。
    `tombstone_oids` 任一命中封板台账 → 同样恒拦截。
    墓碑台账损坏 → 写侧失败关闭（O6/N8a），undo 恒拦截 exit 7。
    """
    _tombstones, tombstones_corrupt = read_tombstones_ledger(store)
    if tombstones_corrupt:
        raise InvalidInput(
            "UNDO_BLOCKED: 墓碑台账损坏（失败关闭），请先修复或删除 tombstones/index.json"
        )
    published_oids, ledger_corrupt = read_published_oids(store)
    if ledger_corrupt:
        raise InvalidInput("UNDO_BLOCKED: 已发布封板跳不可回滚")
    candidates: list = []
    value = payload.get("tombstone_oids")
    if isinstance(value, list):
        candidates.extend(oid for oid in value if isinstance(oid, str) and oid)
    for oid in candidates:
        if oid in published_oids:
            raise InvalidInput("UNDO_BLOCKED: 已发布封板记录不可回滚")
    new_hop = str(payload.get("new_hop") or "")
    if not new_hop:
        return
    loaded = _load_hop(store, new_hop)
    if loaded is None:
        return
    try:
        hop_oid = compute_hop_oid(loaded.hop)
    except ValueError:
        return
    if hop_oid in published_oids:
        raise InvalidInput("UNDO_BLOCKED: 已发布封板跳不可回滚")


def _undo_post_hash_check(store, payload: dict, force: bool) -> None:
    """post_hashes 校验（--force 仅放宽此层，D-P27）。"""
    if force:
        return
    for path_text, expected_sha in payload.get("post_hashes", {}).items():
        actual = file_sha256(Path(path_text))
        if actual != expected_sha:
            raise InvalidInput(
                {
                    "detail": "UNDO_BLOCKED：磁盘文件哈希与快照不一致（--force 可放宽）",
                    "path": path_text, "expected": expected_sha, "actual": actual,
                }
            )


def _bump_restored_md_watermarks(store, per_topic_watermarks: dict, restored_paths) -> None:
    """仅本次 undo 实际恢复的 md：frontmatter next_seq 取 max(还原值, 撤前已用最大+1)。

    撤前值+1 = 该号已被撤回的保存用过——永不复用；旁观主题不受影响。
    """
    for path_text in restored_paths or []:
        md_path = Path(path_text)
        topic_id = md_path.name[:-3]
        own = per_topic_watermarks.get(topic_id)
        if not own or not md_path.is_file():
            continue
        try:
            text = md_path.read_text(encoding="utf-8")
            doc = parse_topic_md(text)
        except (OSError, ValueError, UnsupportedSchemaVersion):
            continue
        bumped = False
        for track, value in own.items():
            try:
                value = int(value)
            except (TypeError, ValueError):
                continue
            if int(doc.next_seq.get(track, 0) or 0) <= value:
                doc.next_seq[track] = value + 1
                bumped = True
        if not bumped:
            continue
        new_text = re.sub(
            r"^next_seq: .*$",
            "next_seq: " + json.dumps(doc.next_seq, ensure_ascii=False, separators=(", ", ": ")),
            text, count=1, flags=re.MULTILINE,
        )
        atomic_write_text(md_path, new_text)


_LEGACY_UNDO_OP_TYPES = ("k_save", "k_amend", "k_delete", "k_merge")


def _is_legacy_undo_entry(store, op_type: str, payload: dict) -> bool:
    """遗留知识维 undo 栈项谓词：知识 op_type 或含 knowledge/ / k_revs/ 路径。"""
    if str(op_type) in _LEGACY_UNDO_OP_TYPES:
        return True
    paths: list = []
    for key in ("pre_files", "post_hashes"):
        mapping = payload.get(key)
        if isinstance(mapping, dict):
            paths.extend(mapping.keys())
    created = payload.get("created")
    if isinstance(created, list):
        paths.extend(created)
    root = store.root.resolve()
    for path_text in paths:
        if not isinstance(path_text, str):
            continue
        try:
            rel = Path(path_text).resolve().relative_to(root)
            if rel.parts and rel.parts[0] in ("knowledge", "k_revs"):
                return True
        except (ValueError, OSError):
            pass
        norm = path_text.replace("\\", "/")
        if (
            norm.startswith("knowledge/") or "/knowledge/" in norm
            or norm.startswith("k_revs/") or "/k_revs/" in norm
        ):
            return True
    return False


def _undo_payload(store, conn, args) -> dict:
    """undo：D-P19 journal → 幂等绝对还原（恢复文件 + 删除新建 + rebuild 全库重算）。

    遗留知识维栈项（k_* op_type 或含 knowledge/ / k_revs/ 路径）失败关闭
    （UNDO_BLOCKED exit 7，0 写盘、绝不触碰 knowledge/）；`--discard-legacy`
    显式弹出并记录该栈顶遗留条目，使下方 Topic 条目重新可达。
    """
    # N8a 写侧失败关闭必须先于空栈返回：损坏的墓碑台账下即使栈为空也不得返回 OK。
    _tombstones, tombstones_corrupt = read_tombstones_ledger(store)
    if tombstones_corrupt:
        raise InvalidInput(
            "UNDO_BLOCKED: 墓碑台账损坏（失败关闭），请先修复或删除 tombstones/index.json"
        )
    discard_legacy = bool(getattr(args, "discard_legacy", False))
    entry = pop_undo(conn)
    if entry is None:
        if discard_legacy:
            return {
                "status": "OK", "action": "discard-legacy", "discarded": False,
                "note": "回滚栈为空（LIMIT 3 已尽或从未写入）",
            }
        return {"status": "OK", "note": "回滚栈为空（LIMIT 3 已尽或从未写入）"}
    try:
        payload = json.loads(entry["payload_json"]) if isinstance(
            entry.get("payload_json"), str
        ) else entry.get("payload", entry)
    except ValueError:
        payload = entry.get("payload", {})
    if not isinstance(payload, dict):
        payload = {}
    op_type = str(entry.get("op_type", ""))
    is_legacy = _is_legacy_undo_entry(store, op_type, payload)
    if discard_legacy:
        if not is_legacy:
            raise InvalidInput({
                "detail": (
                    "栈顶撤销条目不是遗留知识维条目（--discard-legacy 仅用于清除 "
                    "k_save/k_amend/k_delete/k_merge 或含 knowledge//k_revs/ 路径的栈项）"
                ),
                "op_type": op_type,
            })
        record = {
            "op_type": op_type,
            "summary": str(entry.get("summary", "")),
            "undo_id": entry.get("undo_id"),
        }
        message = (
            f"已丢弃并记录遗留知识维撤销条目: op_type={op_type} "
            f"summary={record['summary']}"
        )
        try:
            sys.stderr.write(message + "\n")
        except Exception:
            pass
        return {
            "status": "OK", "action": "discard-legacy", "discarded": True,
            "discarded_legacy": record, "note": message,
        }
    if is_legacy:
        raise InvalidInput({
            "detail": (
                "UNDO_BLOCKED：栈顶为遗留知识维撤销条目（精简版 topicdock 不再执行知识维回滚，"
                "绝不修改 knowledge/）"
            ),
            "legacy_undo": True,
            "op_type": op_type,
            "summary": str(entry.get("summary", "")),
            "hint": "如需放弃该遗留条目以继续撤销下方 Topic 条目：topicdock undo --discard-legacy",
        })
    # 入口拒绝：journal 残留 = 上次回滚未完成——先 doctor/手动清理，不静默覆盖
    journal_path = store.root / ".topicdock-undo-pending.json"
    if journal_path.is_file():
        raise InvalidInput(
            "检测到未完成的回滚 journal（.topicdock-undo-pending.json）——"
            "上次 undo 中断后恢复计划未完成重放；请手动删除该文件后再撤销下一步"
        )
    # 1. 校验：封板台账（恒强制，D8） + 子跳引用（恒强制，D-P27） +
    #    post_hashes（--force 可放宽）——均在 journal 写之前；
    #    拦截时栈弹出随调用方事务回滚恢复
    _undo_published_block_check(store, payload)
    hops_to_remove: set = set()
    if op_type in ("save", "merge", "amend"):
        new_hop = str(payload.get("new_hop", ""))
        if new_hop:
            # amend 不删跳只还原内容——但 head 被外部子跳引用时还原仍可能
            # 撕裂快照依赖（防御栈异常态），按恒强制口径纳入检查
            hops_to_remove = {new_hop}
    _undo_child_block_check(conn, hops_to_remove)
    _undo_post_hash_check(store, payload, force=bool(getattr(args, "force", False)))
    # 2. journal 原子写（D-P19：含各主题水位的绝对还原计划；执行前落盘）
    per_topic_watermarks: dict = {}
    for row in conn.execute(
        "SELECT topic_id, next_seq_json FROM topics"
    ).fetchall():
        try:
            watermarks = json.loads(row["next_seq_json"])
            if isinstance(watermarks, dict):
                per_topic_watermarks[row["topic_id"]] = watermarks
        except ValueError:
            continue
    atomic_write_text(
        journal_path,
        json.dumps(
            {
                "undo_id": entry.get("undo_id"), "op_type": op_type,
                "payload": payload, "watermarks": per_topic_watermarks,
            },
            ensure_ascii=False, sort_keys=True,
        ),
    )
    # pop 先提交：rebuild 的旧栈保留必须读到「已扣减」的栈——否则
    # 已弹条目被复原回新库（弹出永久失效）
    conn.commit()
    # 3. 幂等重放：恢复文件 → 删新建 → bump → rebuild 全库重算。
    #    恢复段任何异常：条目回压栈顶（新连接）+ amend 的 hop 写回 post 态
    #    （见下）——undo 安全中止，下次可重试；journal 随回压成功删除。
    #    rebuild 前关闭连接：旧连接持有 os.replace 后的脱链 inode，
    #    其后的 WAL 清理竞态可能误删新库的 -wal。
    amend_post_hop: dict = {}
    if op_type == "amend":
        for path_text in payload.get("pre_files", {}):
            path = Path(path_text)
            if (path.parent.name == "hops" or path.suffix == ".md") and (
                "hops" in path.parts or "/hops/" in str(path)
            ):
                try:
                    amend_post_hop[str(path)] = path.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    pass
        if not amend_post_hop:  # md 在 topics/、hop 在 hops/——只快照 hops/ 的
            for path_text in payload.get("pre_files", {}):
                path = Path(path_text)
                if "hops" in path.parts:
                    try:
                        amend_post_hop[str(path)] = path.read_text(encoding="utf-8")
                    except (OSError, UnicodeDecodeError):
                        pass
    conn.close()
    try:
        for path_text, content in payload.get("pre_files", {}).items():
            atomic_write_text(Path(path_text), content)
        for path_text in payload.get("created", []):
            Path(path_text).unlink(missing_ok=True)
        _bump_restored_md_watermarks(
            store, per_topic_watermarks, payload.get("pre_files", {})
        )
        rebuild_db_from_markdown(store)
    except BaseException:
        # 回压用新连接：rebuild 的 os.replace 可能把原 conn 脱链（旧库 inode），
        # 写旧连接 = 条目丢失；回压成功后 journal 删除（栈重新成为权威来源）
        # amend：hop 已回旧内容而 DB 仍是 amend 后登记——⑤ 会判损坏级联删主题；
        # 先把 hop 写回 post 态使撤销安全中止（amend 保留），再回压
        if amend_post_hop:
            for path_text, post_content in amend_post_hop.items():
                try:
                    atomic_write_text(Path(path_text), post_content)
                except OSError:
                    pass
        try:
            restore_conn = get_or_create_db(store)
            try:
                push_undo(restore_conn, op_type, str(entry.get("summary", "")), payload)
                restore_conn.commit()
            finally:
                restore_conn.close()
            journal_path.unlink(missing_ok=True)
        except Exception:
            pass  # 回压失败时 journal 保留（入口拒绝路径仍有效）
        raise
    journal_path.unlink(missing_ok=True)
    restored = sorted(payload.get("pre_files", {}).keys()) or payload.get("topic_ids", [])
    return {
        "status": "OK", "restored": restored, "op_type": op_type,
        "summary": str(entry.get("summary", "")),
    }


def _published_ledger_report(store) -> dict:
    """doctor 封板台账巡检：缺失/合法 → ok；损坏 → invalid（失败关闭）。"""
    oids, is_corrupt = read_published_oids(store)
    if is_corrupt:
        return {
            "name": "published_ledger", "status": "invalid",
            "detail": "封板台账损坏（失败关闭）：拒绝原地 amend 与一切 undo",
        }
    if not oids:
        return {"name": "published_ledger", "status": "ok", "detail": "无封板记录"}
    return {
        "name": "published_ledger", "status": "ok",
        "detail": f"已封板 {len(oids)} 跳",
    }


def _hop_oid_drift_report(store, conn) -> dict:
    """doctor hop_oid 漂移巡检（非破坏性，仅 doctor 路径）。

    扫描存活主题可达跳：跳头含 `hop_oid` 且与实时重算不一致 → 列出；无该键的
    存量旧跳不算漂移；单跳重算抛 ValueError 降级为该跳的明细项，不让 doctor 崩溃。
    """
    live: set[str] = set()
    for row in conn.execute("SELECT head_hop FROM topics").fetchall():
        live |= _db_reachable(conn, row["head_hop"])
    drift: list[str] = []
    failed: list[str] = []
    for hop_id in sorted(live):
        loaded = _load_hop(store, hop_id)
        if loaded is None or "hop_oid" not in loaded.hop.header:
            continue
        cached = loaded.hop.header.get("hop_oid")
        cached = cached if isinstance(cached, str) else ""
        try:
            actual = compute_hop_oid(loaded.hop)
        except ValueError as exc:
            failed.append(f"{hop_id}（重算失败：{exc}）")
            continue
        if cached != actual:
            drift.append(f"{hop_id}（缓存 {cached or '<空>'} ≠ 实算 {actual}）")
    items = drift + failed
    return {
        "name": "hop_oid_drift", "status": "drift" if items else "ok",
        "detail": "; ".join(items) if items else "无跳头 hop_oid 漂移",
    }


def _match_index_doctor_report(conn) -> dict:
    """无参 doctor 固定附加的 match_index 巡检项；ok 时顺带 integrity-check。"""
    if _FTS5_AVAILABLE is False:
        return {
            "name": "match_index",
            "status": "unavailable",
            "detail": "SQLite 未启用 FTS5；匹配索引不可用",
        }
    try:
        count = match_index_health(conn)
    except sqlite3.DatabaseError as exc:
        return {
            "name": "match_index",
            "status": "mismatch",
            "detail": f"完整性校验失败: {exc}",
        }
    return {
        "name": "match_index",
        "status": "ok",
        "detail": f"{_MATCH_INDEX_SCHEMA}，{count} 行，integrity-check 通过",
    }


def _tombstones_ledger_report(store) -> dict:
    _ledger, is_corrupt = read_tombstones_ledger(store)
    if is_corrupt:
        return {
            "name": "tombstones_ledger",
            "status": "invalid",
            "detail": "墓碑台账损坏，请修复或删除 tombstones/index.json",
        }
    return {"name": "tombstones_ledger", "status": "ok"}


def _doctor_payload(store, conn_unused, args) -> dict:
    """doctor [--rebuild]：无参 = 七步自愈巡检 + 封板台账/oid 漂移/索引/遗留告警；
    --rebuild = 强制冷重建（保留既有封板台账；存在日志时先尝试收敛）。"""
    if getattr(args, "rebuild", False):
        reports = rebuild_db_from_markdown(store)
        names = {check.get("name") for check in reports}
        if "tombstones_ledger" not in names:
            reports.append(_tombstones_ledger_report(store))
        legacy = legacy_pending_report(store)
        if legacy.get("status") != "ok" and not any(
            check.get("name") == "legacy_pending" for check in reports
        ):
            reports.append(legacy)
        payload = {"status": "OK", "checks": reports}
        payload["sync_hook"] = _sync_hook_doctor_report()
        return payload
    conn, reports = ensure_store_healthy(store)
    try:
        conn.commit()
        reports.append(_published_ledger_report(store))
        reports.append(_hop_oid_drift_report(store, conn))
        # doctor 专属：存量过转义实体收敛（不进 ensure_store_healthy 七步序列）
        reports.extend(legacy_entity_cleanup(store, conn))
        if not any(check.get("name") == "match_index" for check in reports):
            reports.append(_match_index_doctor_report(conn))
        if not any(check.get("name") == "tombstones_ledger" for check in reports):
            reports.append(_tombstones_ledger_report(store))
        legacy = legacy_pending_report(store)
        if legacy.get("status") != "ok" and not any(
            check.get("name") == "legacy_pending" for check in reports
        ):
            reports.append(legacy)
        conn.commit()
    finally:
        conn.close()
    payload = {"status": "OK", "checks": reports}
    payload["sync_hook"] = _sync_hook_doctor_report()
    return payload


def cmd_merge(args) -> tuple[dict, int]:
    """`topicdock merge <src> <dst> [--summary "..."]`（唯一入口之外的 DAG 合流写入）。"""
    store, early = _read_command_common(args)
    if early is not None:
        return early
    record_spec: dict = {}
    with store.exclusive_lock():
        conn, _heal = ensure_store_healthy(store)
        assert_no_stuck_tombstone_pending(store)
        prior_dst = conn.execute(
            "SELECT head_hop, md_sha256 FROM topics WHERE topic_id=?",
            (str(getattr(args, "dst", "")),),
        ).fetchone()
        try:
            result = _merge_payload(store, conn, args)
            deferred = result.pop("_deferred", [])
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        for path in deferred:
            path.unlink(missing_ok=True)
        try:
            record_spec = _record_spec_from_topic_merge(result, prior_dst)
        except BaseException:
            record_spec = {}
    if record_spec:
        _record_session_watermark(store, **record_spec)
    return result, EXIT_OK


def cmd_delete(args) -> tuple[dict, int]:
    """`topicdock delete <expr> [--dry-run] [--yes]`（预览表达式 / --yes 仅显式 id）。"""
    store, early = _read_command_common(args)
    if early is not None:
        return early
    with store.exclusive_lock():
        conn, _heal = ensure_store_healthy(store)
        assert_no_stuck_tombstone_pending(store)
        try:
            result = _delete_payload(store, conn, args)
            pending = result.pop("_pending", None)
            deferred = result.pop("_deferred", [])
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        if pending is not None:
            complete_tombstone_pending(store, pending)
        else:
            for path in deferred:
                path.unlink(missing_ok=True)
    return result, EXIT_OK


def cmd_undo(args) -> tuple[dict, int]:
    """`topicdock undo [--force]`：弹出栈顶（LIMIT 3），绝对还原 + 高水位不回退。"""
    store, early = _read_command_common(args)
    if early is not None:
        return early
    with store.exclusive_lock():
        conn, _heal = ensure_store_healthy(store)
        assert_no_stuck_tombstone_pending(store)
        try:
            result = _undo_payload(store, conn, args)
            try:
                conn.commit()
            except Exception:
                pass  # _undo_payload 已在 rebuild 前关闭连接（WAL 竞态防护）
        except BaseException:
            try:
                conn.rollback()
            except Exception:
                pass  # 连接可能已关（rebuild 内部自管事务）
            raise
    return result, EXIT_OK


def cmd_doctor(args) -> tuple[dict, int]:
    """`topicdock doctor [--rebuild] [--pending status|forward|abort] [--yes]`（D6 脱困闭环）。"""
    store, early = _read_command_common(args)
    if early is not None:
        return early
    pending = str(getattr(args, "pending", "") or "")
    yes = bool(getattr(args, "yes", False))
    rebuild = bool(getattr(args, "rebuild", False))
    if pending and rebuild:
        raise InvalidInput("--rebuild 与 --pending 互斥（两类恢复动作不可同时执行）")
    if yes and pending != "abort":
        raise InvalidInput("--yes 仅可与 --pending abort 组合")
    with store.exclusive_lock():
        if pending == "status":
            # 零写盘：在 ensure_store_healthy 之前分支，跳过自愈写盘过程
            result = doctor_pending_action(store, "status", yes)
        elif pending in ("forward", "abort"):
            result = doctor_pending_action(store, pending, yes)
        else:
            result = _doctor_payload(store, None, args)
    try:
        _gc_watermarks()
    except BaseException:
        pass
    try:
        _gc_stop_guard()
    except BaseException:
        pass
    return result, EXIT_OK


# ---------- 读路径命令（use / list / view / match / trace，D-P2 全命令持排他锁） ----------

_LIST_ROWS_SQL = (
    "SELECT topic_id, title, updated_at FROM topics ORDER BY updated_at DESC, topic_id ASC"
)


def _list_topic_rows(conn, filter_kw=None) -> list:
    """list 同序全量行（updated_at 倒序）；--filter 大小写不敏感子串（topic_id/title）。"""
    rows = conn.execute(_LIST_ROWS_SQL).fetchall()
    if filter_kw:
        kw = str(filter_kw).lower()
        rows = [
            row for row in rows
            if kw in str(row["topic_id"]).lower() or kw in str(row["title"]).lower()
        ]
    return rows


def _list_page(conn, *, page: int, page_size: int, filter_kw, show_all: bool) -> dict:
    """list 分页核心（编号在过滤后的全集上 1-based 全局连续，跨页连续）。"""
    rows = _list_topic_rows(conn, filter_kw)
    total = len(rows)
    if show_all:
        page, page_size = 1, total
    start = (page - 1) * page_size
    items = [
        {
            "index": start + offset + 1,
            "topic_id": row["topic_id"],
            "title": row["title"],
            "updated_at": row["updated_at"],
        }
        for offset, row in enumerate(rows[start : start + page_size])
    ]
    return {
        "status": "OK", "page": page, "page_size": page_size,
        "total": total, "items": items,
    }


def _resolve_topic_selector(conn, selector):
    """selector → topics 行：纯数字按 list 同序 1-based 编号，其余 topic_id 精确匹配。"""
    if selector is None or str(selector) == "":
        return None
    text = str(selector)
    if re.fullmatch(r"[0-9]+", text):
        rows = conn.execute(
            "SELECT topic_id, title, updated_at, head_hop FROM topics"
            " ORDER BY updated_at DESC, topic_id ASC"
        ).fetchall()
        index = int(text)
        if index < 1 or index > len(rows):
            raise TopicNotFoundError(f"序号超出主题列表范围: {index}")
        return rows[index - 1]
    row = conn.execute(
        "SELECT topic_id, title, updated_at, head_hop FROM topics WHERE topic_id=?",
        (text,),
    ).fetchone()
    if row is None:
        raise TopicNotFoundError(f"主题不存在: {text}")
    return row


def _mount_topic(store, conn, topic_id: str) -> dict:
    """use/view 命中后的挂载载荷：md 全文 + head_hop + base_sha + artifacts 三态探测。"""
    row = conn.execute(
        "SELECT md_sha256 FROM topics WHERE topic_id=?", (topic_id,)
    ).fetchone()
    md_path = store.topics_dir / f"{topic_id}.md"
    text = md_path.read_text(encoding="utf-8")
    doc = parse_topic_md(text)
    return {
        "status": "OK",
        "topic_id": topic_id,
        "text": text,
        "head_hop": str(doc.head_hop),
        "base_sha": str(row["md_sha256"]) if row is not None else "",
        "artifacts": probe_artifact_links(doc, Path.cwd()),
    }


def _render_block_text(block) -> str:
    """单块文本：`### [item] (op=...)` 标题 + 逐字段行（与 render_hop_md 同序同格式）。"""
    lines = [_render_block_title(block)]
    for name in _HOP_FIELD_ORDER:
        if name in block.fields:
            lines.extend(_render_field_lines(name, block.fields[name]))
    return "\n".join(lines)


def _block_entry_for(store, row, hop_cache=None) -> dict:
    """trace 的单块条目：加载分片 → 渲染该跳中 item_id 匹配的块；缺失 → missing 标注。"""
    entry = {"hop_id": row["hop_id"], "op": row["op"]}
    loaded = _load_hop(store, row["hop_id"], hop_cache)
    if loaded is None:
        entry["missing"] = True
        return entry
    texts = [
        _render_block_text(block)
        for block in loaded.hop.blocks if block.item_id == row["item_id"]
    ]
    if texts:
        entry["text"] = "\n\n".join(texts)
    return entry


def _trace_auto_item_ids(doc) -> list:
    """auto 追根目标：当前全部未决 `[Q]` + 状态为 `[~]` 的 `[A]`（保序去重）。"""
    item_ids = [item.item_id for item in doc.items.get("Q", [])]
    item_ids.extend(
        item.item_id for item in doc.items.get("A", []) if item.a_state == "~"
    )
    return list(dict.fromkeys(item_ids))


def _split_trace_items(spec) -> list:
    """逗号拆分的显式条目清单（去空白、保序去重）；空集 → InvalidInput。"""
    item_ids = [part.strip() for part in str(spec).split(",") if part.strip()]
    item_ids = list(dict.fromkeys(item_ids))
    if not item_ids:
        raise InvalidInput("--trace 需要 auto 或至少一个 item_id")
    return item_ids


def _validate_trace_spec(spec) -> None:
    """`auto` 或非空逗号清单；仅做语法校验（空集 → InvalidInput）。"""
    if spec is None or str(spec).strip() == "auto":
        return
    _split_trace_items(spec)


def _trace_item_ids(doc, spec) -> list:
    if str(spec).strip() == "auto":
        return _trace_auto_item_ids(doc)
    return _split_trace_items(spec)


def _trace_item_payload(store, conn, topic_id: str, item_id: str, hop_cache) -> dict:
    """单条目 trace 字典（与既有单条目 `cmd_trace_locked` 返回同构）。"""
    trace = get_item_trace(conn, topic_id, item_id)
    if not trace["blocks"] and not trace["links"]:
        raise ItemNotFoundError(f"条目不存在: {topic_id}:{item_id}")
    blocks = []
    for block_row in list(trace["blocks"]) + list(trace["ancestry"]):
        entry = _block_entry_for(store, block_row, hop_cache)
        if str(block_row.get("topic_id", topic_id)) != topic_id:
            entry["from_topic"] = str(block_row["topic_id"])  # 跨主题递归区分
        blocks.append(entry)
    # 被推翻条目的去向块：successor(overturn) 所在跳的推翻块并入 blocks 尾部
    for succ in trace["successors"]:
        if succ["link_type"] != "overturn":
            continue
        entry = {"hop_id": succ["hop_id"], "op": "overturn"}
        loaded = _load_hop(store, succ["hop_id"], hop_cache)
        if loaded is None:
            entry["missing"] = True
        else:
            texts = [
                _render_block_text(block)
                for block in loaded.hop.blocks if block.item_id == succ["item_id"]
            ]
            if texts:
                entry["text"] = "\n\n".join(texts)
        blocks.append(entry)
    successor_notes = []
    for succ in trace["successors"]:
        target = succ["item_id"]
        if succ["topic_id"] != topic_id:  # 同主题省 topic 前缀
            target = f"{succ['topic_id']}:{succ['item_id']}"
        successor_notes.append(f"于 {succ['hop_id']} {succ['link_type']} 转入 {target}")
    return {
        "status": "OK", "topic_id": topic_id, "item_id": item_id,
        "blocks": blocks, "links": trace["links"],
        "successor": trace["successors"], "successor_notes": successor_notes,
    }


def _collect_traces(store, conn, topic_id: str, item_ids, hop_cache) -> dict:
    """批量追根；显式条目缺失置 `{"missing_item": true}` 不中断主挂载。"""
    traces: dict = {}
    for item_id in item_ids:
        try:
            traces[item_id] = _trace_item_payload(
                store, conn, topic_id, item_id, hop_cache
            )
        except ItemNotFoundError:
            traces[item_id] = {"missing_item": True}
    return traces


def _attach_mount_traces(store, conn, payload: dict, args, hop_cache) -> dict:
    """挂载成功后按 `--trace <auto|items>` 附加同轮内联历史块。"""
    spec = getattr(args, "trace", None)
    if spec is None:
        return payload
    doc = parse_topic_md(payload["text"])
    payload["traces"] = _collect_traces(
        store, conn, payload["topic_id"], _trace_item_ids(doc, spec), hop_cache
    )
    return payload



def _history_entry(header: dict, hop_id: str) -> dict:
    """view --history 单条跳摘要：可选 model 仅非空 str 透传，非 str 容错为缺失。"""
    entry = {
        "hop_id": hop_id,
        "created_at": str(header.get("created_at", "")),
        "actor": str(header.get("actor", "")),
        "summary": str(header.get("summary", "")),
    }
    model = header.get("model")
    if isinstance(model, str) and model:
        entry["model"] = model
    return entry


def _own_chain_history(store, head_hop: str, topic_id: str) -> list:
    """断链时的可达部分 + 中断标注（head 最前；完整链走 cmd_view_locked 的 walk 分支）。"""
    entries: list = []
    seen: set = set()
    cur: str | None = str(head_hop)
    while cur is not None:
        if cur in seen:
            entries.append({"hop_id": cur, "missing": True, "note": "链中断"})
            return entries
        seen.add(cur)
        loaded = _load_hop(store, cur)
        if loaded is None:
            entries.append({"hop_id": cur, "missing": True, "note": "链中断"})
            return entries
        if loaded.hop.header.get("topic_origin") != topic_id:
            return entries  # fork 边界：链完整（与 _walk_origin_chain 同口径）
        header = loaded.hop.header
        entries.append(_history_entry(header, cur))
        parents = [str(p) for p in (header.get("parents") or [])]
        cur = parents[0] if parents else None
    return entries


def _read_command_common(args):
    """读命令通用开头（照抄 cmd_save 模式）；返回 (store, conn) 或 UNINITIALIZED 结果。"""
    start_dir = Path(args.workspace) if getattr(args, "workspace", None) else None
    store = resolve_store(start_dir, getattr(args, "store_dir", None))
    if store is None or not _is_initialized_store(store.root):
        return None, (
            {
                "status": "UNINITIALIZED_STORE", "default_global": "~/.topicdock",
                "workspace_local": str(Path.cwd() / ".topicdock"),
            },
            EXIT_UNINITIALIZED_STORE,
        )
    return store, None


def cmd_use(args) -> tuple[dict, int]:
    """`topicdock use [<topic_id|index>]` —— 挂载主题（无 selector 时列出候选）。"""
    store, early = _read_command_common(args)
    if early is not None:
        return early
    record_topic = None
    with store.exclusive_lock():
        conn, _reports = ensure_store_healthy(store)
        try:
            result = cmd_use_locked(store, conn, args)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        if (
            isinstance(result, dict)
            and result.get("topic_id")
            and result.get("head_hop")
            and isinstance(result.get("text"), str)
        ):
            record_topic = _watermark_topic_update(
                result["topic_id"],
                result["head_hop"],
                result.get("base_sha"),
                mode="read",
                active=True,
            )
    if record_topic is not None:
        _record_session_watermark(store, topics=[record_topic])
    return result, EXIT_OK


def cmd_use_locked(store, conn, args) -> dict:
    selector = getattr(args, "topic", None)
    if selector is None or str(selector) == "":
        rows = _list_topic_rows(conn)
        if not rows:
            return {
                "status": "OK", "topic_id": None,
                "note": "store 尚无主题：先调 topicdock init / 首次 save 建档",
            }
        if len(rows) == 1:
            payload = _mount_topic(store, conn, rows[0]["topic_id"])
            return _attach_mount_traces(store, conn, payload, args, {})
        listing = _list_page(conn, page=1, page_size=10, filter_kw=None, show_all=False)
        listing["hint"] = "回复序号挂载对应主题；或用 --page 翻页 / --filter 过滤后再挂载"
        return listing
    row = _resolve_topic_selector(conn, selector)
    payload = _mount_topic(store, conn, row["topic_id"])
    return _attach_mount_traces(store, conn, payload, args, {})


def cmd_list(args) -> tuple[dict, int]:
    """`topicdock list [--page P] [--page-size N] [--all] [--filter <kw>]`。"""
    store, early = _read_command_common(args)
    if early is not None:
        return early
    with store.exclusive_lock():
        conn, _reports = ensure_store_healthy(store)
        try:
            result = cmd_list_locked(store, conn, args)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return result, EXIT_OK


def cmd_list_locked(store, conn, args) -> dict:
    return _list_page(
        conn,
        page=getattr(args, "page", None) or 1,
        page_size=getattr(args, "page_size", None) or 10,
        filter_kw=getattr(args, "filter", None),
        show_all=bool(getattr(args, "all", False)),
    )


def cmd_view(args) -> tuple[dict, int]:
    """`topicdock view <topic_id|index> [--history]`。"""
    store, early = _read_command_common(args)
    if early is not None:
        return early
    with store.exclusive_lock():
        conn, _reports = ensure_store_healthy(store)
        try:
            result = cmd_view_locked(store, conn, args)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return result, EXIT_OK


def _topic_history_entries(store, row, topic_id: str) -> list:
    """view --history 的逆拓扑摘要链（head 最前；断链走可达部分 + 中断标注）。"""
    chain, _missing, _invalid = _walk_origin_chain(store, row["head_hop"], topic_id)
    if chain is not None:
        return [
            _history_entry(
                loaded.hop.header,
                str(loaded.hop.header.get("hop_id", "")),
            )
            for loaded in reversed(chain)  # 逆拓扑（时间倒序）：head 在最前
        ]
    return _own_chain_history(store, row["head_hop"], topic_id)


def _find_own_chain_hop(store, row, topic_id: str, hop_id: str):
    """严格 own 链定位：链完整走 walk；断链时沿首父回溯至 fork 边界。"""
    chain, _missing, _invalid = _walk_origin_chain(store, row["head_hop"], topic_id)
    if chain is not None:
        for loaded in chain:
            if str(loaded.hop.header.get("hop_id", "")) == hop_id:
                return loaded
        return None
    seen: set = set()
    current = str(row["head_hop"])
    while current:
        if current in seen:
            return None
        seen.add(current)
        loaded = _load_hop(store, current)
        if loaded is None:
            return None
        if str(loaded.hop.header.get("topic_origin", "")) != topic_id:
            return None  # fork 边界：链外跳一律视为外来跳
        if current == hop_id:
            return loaded
        parents = [str(parent) for parent in (loaded.hop.header.get("parents") or [])]
        current = parents[0] if parents else ""
    return None


def _hop_view_payload(store, row, topic_id: str, hop_id) -> dict:
    """`topicdock view --hop <H_id>`：严格 own 链校验后渲染跳头 + 全部块。"""
    text = str(hop_id or "")
    if re.fullmatch(r"H\d+", text) is None:
        raise InvalidInput(f"--hop 需要 H<数字>: {text!r}")
    loaded = _find_own_chain_hop(store, row, topic_id, text)
    if loaded is None:
        raise InvalidInput(f"跳不属于该主题 own 链: {text}")
    header = loaded.hop.header
    header_fields = {
        key: str(header.get(key, ""))
        for key in (
            "hop_id", "topic_origin", "title", "created_at", "actor",
            "summary", "next_focus",
        )
    }
    if isinstance(header.get("model"), str) and header.get("model"):
        header_fields["model"] = header["model"]
    blocks = [
        {
            "item_id": str(block.item_id),
            "op": str(block.op),
            "text": _render_block_text(block),
        }
        for block in loaded.hop.blocks
    ]
    return {
        "status": "OK",
        "topic_id": topic_id,
        "hop_id": text,
        "header": header_fields,
        "blocks": blocks,
    }


def cmd_view_locked(store, conn, args) -> dict:
    row = _resolve_topic_selector(conn, getattr(args, "topic", None))
    if row is None:
        raise TopicNotFoundError("view 需要主题 selector")
    topic_id = row["topic_id"]
    hop_id = getattr(args, "hop", None)
    if hop_id is not None:
        payload = _hop_view_payload(store, row, topic_id, hop_id)
        if getattr(args, "history", False):
            payload["history"] = _topic_history_entries(store, row, topic_id)
        return payload
    if not getattr(args, "history", False):
        md_path = store.topics_dir / f"{topic_id}.md"
        text = md_path.read_text(encoding="utf-8")
        payload = {"status": "OK", "topic_id": topic_id, "text": text}
        payload["artifacts"] = probe_artifact_links(
            parse_topic_md(text), Path.cwd()
        )
        return payload
    return {
        "status": "OK",
        "topic_id": topic_id,
        "history": _topic_history_entries(store, row, topic_id),
    }


def _reject_removed_match_scope(scope) -> None:
    """`--scope knowledge|all` 的响亮拒绝（exit 7, 0 writes, 指向 knowledgedock）。"""
    if scope in ("all", "knowledge"):
        raise InvalidInput(
            f"topicdock match --scope {scope} 已移除：知识维检索已迁移至 knowledgedock；"
            "请使用 `knowledgedock search`，或省略 --scope / 使用 --scope topic 仅检索主题"
        )


def cmd_match(args) -> tuple[dict, int]:
    """`topicdock match [--topic <kw> ...] [--tier all|partial|any] [--recent]`。"""
    _reject_removed_match_scope(getattr(args, "scope", None))  # 0 写盘：先于自愈
    store, early = _read_command_common(args)
    if early is not None:
        return early
    with store.exclusive_lock():
        conn, _reports = ensure_store_healthy(store)
        try:
            result = cmd_match_locked(store, conn, args)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return result, EXIT_OK


def _match_hint(recall: dict) -> str | None:
    """非 --recent 匹配的完备四分支 hint（design §3.3）。"""
    returned = recall["returned"]
    any_term = recall["any_term"]
    total = recall["total"]
    if 1 <= returned <= 5 and any_term == returned:
        return None  # 精准窄命中：无需引导
    if returned == 0:
        if any_term > 0:
            return (
                f"无全词命中；{recall['partial']} 个主题命中多数、"
                f"{any_term} 个主题命中任一词元。可用 --tier partial|any 放宽或换词。"
            )
        return (
            f"0/{total} 个主题命中查询词；请换更通用的关键词，"
            "或用 topicdock match --recent / topicdock list 查看现有主题。"
        )
    if returned > 5:
        hint = (
            f"{returned}/{total} 个主题命中（前 5 条附完整正文）；"
            "可再加一个 --topic 关键词缩小范围"
        )
        if any_term > returned:
            hint += (
                f"，或用 --tier partial|any 查看其余 {any_term - returned} 条部分命中"
            )
        return hint
    # 1 <= returned <= 5 且 any_term > returned
    return (
        f"返回 {returned} 条当前层命中；另有 {any_term - returned} 个主题"
        "只命中部分词元（可用 --tier partial|any 放宽）。"
    )


def cmd_match_locked(store, conn, args) -> dict:
    _reject_removed_match_scope(getattr(args, "scope", None))
    queries = getattr(args, "topic", None) or []
    recent = bool(getattr(args, "recent", False))
    tier = getattr(args, "tier", None)
    if recent and tier is not None:
        raise InvalidInput("--recent 与 --tier 不能同时使用")
    if not queries and not recent:
        raise InvalidInput("match 至少需要一个 --topic 查询词，或使用 --recent")
    trace_spec = getattr(args, "trace", None)
    if trace_spec is not None:
        _validate_trace_spec(trace_spec)
    if recent:
        results = match_topics(conn, [], recent=True)
        recall = None
        hint = None
    else:
        tokens = set()
        for query in queries:
            tokens |= tokenize(query)
        if not tokens:
            raise InvalidInput("查询词没有可索引的词元")
        if len(tokens) > MAX_QUERY_TOKENS:
            raise InvalidInput(
                f"查询词元数 {len(tokens)} 超过上限 {MAX_QUERY_TOKENS}"
            )
        tier = tier or "all"
        # 层内评分与 --tier 取值无关：先取三层全量，再按累计最低层过滤，
        # 使 recall 汇总始终统计全部层。
        combined = match_topics(conn, [str(query) for query in queries], tier="any")
        selected = {"all": {"all"}, "partial": {"all", "partial"}, "any": {"all", "partial", "any"}}
        allowed = selected[tier]
        results = [entry for entry in combined if entry["tier"] in allowed]
        total = conn.execute("SELECT COUNT(*) FROM topics").fetchone()[0]
        recall = {
            "all_terms": sum(1 for entry in combined if entry["tier"] == "all"),
            "partial": sum(1 for entry in combined if entry["tier"] == "partial"),
            "any_term": len(combined),
            "total": total,
            "returned": len(results),
        }
        hint = _match_hint(recall)
    hop_cache: dict = {}
    for offset, entry in enumerate(results):
        if offset < 5:  # 前 ≤5 附完整挂载凭证（D-P16/D9 同口径）
            entry["full"] = True
            text = (
                store.topics_dir / f"{entry['topic_id']}.md"
            ).read_text(encoding="utf-8")
            entry["text"] = text
            doc = parse_topic_md(text)
            entry["head_hop"] = str(doc.head_hop)
            sha_row = conn.execute(
                "SELECT md_sha256 FROM topics WHERE topic_id=?",
                (entry["topic_id"],),
            ).fetchone()
            entry["base_sha"] = str(sha_row["md_sha256"]) if sha_row is not None else ""
            entry["artifacts"] = probe_artifact_links(doc, Path.cwd())
            if trace_spec is not None:
                entry["traces"] = _collect_traces(
                    store, conn, entry["topic_id"],
                    _trace_item_ids(doc, trace_spec), hop_cache,
                )
        else:
            entry["full"] = False
    payload = {"status": "OK", "results": results}
    if recall is not None:
        payload["recall"] = recall
        if hint is not None:
            payload["hint"] = hint
    return payload


def cmd_trace(args) -> tuple[dict, int]:
    """`topicdock trace <topic_id> <item_id>`。"""
    store, early = _read_command_common(args)
    if early is not None:
        return early
    with store.exclusive_lock():
        conn, _reports = ensure_store_healthy(store)
        try:
            result = cmd_trace_locked(store, conn, args)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return result, EXIT_OK


def _trace_items_from_args(args) -> list:
    """trace 位置参数：兼容新 `items`（列表）与旧 `item`（单字符串），逐项逗号拆分。"""
    raw = getattr(args, "items", None)
    if raw is None:
        raw = getattr(args, "item", "")
    chunks = list(raw) if isinstance(raw, (list, tuple)) else [raw]
    item_ids: list = []
    for chunk in chunks:
        for part in str(chunk).split(","):
            part = part.strip()
            if part:
                item_ids.append(part)
    item_ids = list(dict.fromkeys(item_ids))
    if not item_ids:
        raise InvalidInput("trace 需要至少一个 item_id")
    return item_ids


def cmd_trace_locked(store, conn, args) -> dict:
    topic_id = str(getattr(args, "topic", ""))
    item_ids = _trace_items_from_args(args)
    row = conn.execute(
        "SELECT topic_id FROM topics WHERE topic_id=?", (topic_id,)
    ).fetchone()
    if row is None:
        raise TopicNotFoundError(f"主题不存在: {topic_id}")
    hop_cache: dict = {}
    if len(item_ids) == 1:
        return _trace_item_payload(store, conn, topic_id, item_ids[0], hop_cache)
    items: dict = {}
    for item_id in item_ids:
        items[item_id] = _trace_item_payload(store, conn, topic_id, item_id, hop_cache)
    return {
        "status": "OK", "topic_id": topic_id,
        "item_ids": item_ids, "items": items,
    }




# ---------- 墓碑台账快照 / oid ----------

def _snapshot_tombstone_ledger(store, pre_files: dict, created: list) -> bool:
    """把当前墓碑台账全文记入 undo pre_files；首次创建记入 created。

    必须在任何台账写入之前调用；返回台账此前是否已存在。
    """
    if store.tombstones_path.is_file():
        pre_files[str(store.tombstones_path)] = store.tombstones_path.read_text(
            encoding="utf-8"
        )
        return True
    created.append(str(store.tombstones_path))
    return False


def _tombstone_oid(kind: str, uid: str, last_rev_oid: str) -> str:
    return f"tombstone:{kind}:{uid}@{last_rev_oid}"


# ---------- topicdock export（graph / bagit） ----------


def _collect_topic_export(store, conn) -> tuple[list, list]:
    topics: list = []
    hops: dict = {}
    for row in conn.execute(
        "SELECT topic_id, head_hop FROM topics ORDER BY topic_id"
    ).fetchall():
        topic_id = str(row["topic_id"])
        md_path = store.topics_dir / f"{topic_id}.md"
        if not md_path.is_file():
            continue
        topics.append((topic_id, md_path.read_text(encoding="utf-8")))
        reachable = _reachable_hops(store, str(row["head_hop"]))
        if reachable is None:
            continue
        for hop_id, loaded in reachable.items():
            hops[str(hop_id)] = loaded
    return topics, [
        (hop_id, loaded) for hop_id, loaded in sorted(hops.items())
    ]


def _publish_exported_oids(store, hop_entries, ledger) -> int:
    oids: list = []
    for _hop_id, loaded in hop_entries:
        try:
            oids.append(compute_hop_oid(loaded.hop))
        except ValueError:
            continue
    for uid, entry in ledger.items():
        kind = str(entry.get("kind", ""))
        last = str(entry.get("last_rev_oid", ""))
        if kind and last:
            oids.append(_tombstone_oid(kind, str(uid), last))
    if not oids:
        return 0
    mark_published_oids(store, oids)
    return len(set(oids))


def _write_export_files(out: Path, files: dict) -> None:
    for rel_path, text in files.items():
        target = out / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(target, text)


def _graph_manifest(files: dict) -> str:
    lines = []
    for rel_path in sorted(files):
        digest = hashlib.sha256(files[rel_path].encode("utf-8")).hexdigest()
        lines.append(f"{digest}  {rel_path}")
    return "\n".join(lines) + "\n"


def _export_graph_payload(store, conn, args, out: Path) -> dict:
    scope = str(getattr(args, "scope", None) or "all")
    topic_entries, hop_entries = (
        _collect_topic_export(store, conn) if scope in ("all", "topic") else ([], [])
    )

    files: dict = {}
    for topic_id, text in topic_entries:
        files[f"topics/{topic_id}.md"] = text
    for hop_id, loaded in hop_entries:
        files[f"hops/{hop_file_name(str(hop_id))}"] = loaded.path.read_text(
            encoding="utf-8"
        )
    ledger = read_tombstone_ledger_strict(store)
    if ledger:
        files["tombstones/index.json"] = serialize_tombstones_ledger(ledger)

    nodes: list = []
    for topic_id, _text in topic_entries:
        nodes.append({"id": topic_id, "kind": "topic", "slug": topic_id})
    files["graph.json"] = json.dumps(
        {"nodes": nodes, "edges": []}, ensure_ascii=False, indent=2
    ) + "\n"
    files["manifest-sha256.txt"] = _graph_manifest(files)
    _write_export_files(out, files)
    return {
        "status": "OK", "format": "graph", "out": str(out), "scope": scope,
        "topics": len(topic_entries), "hops": len(hop_entries), "graph": True,
    }


def _export_bagit_payload(store, conn, args, out: Path) -> dict:
    scope = str(getattr(args, "scope", None) or "all")
    topic_entries, hop_entries = (
        _collect_topic_export(store, conn) if scope in ("all", "topic") else ([], [])
    )
    ledger = read_tombstone_ledger_strict(store)

    payload_files: dict = {}
    for topic_id, text in topic_entries:
        payload_files[f"topics/{topic_id}.md"] = text
    for hop_id, loaded in hop_entries:
        payload_files[f"hops/{hop_file_name(str(hop_id))}"] = loaded.path.read_text(
            encoding="utf-8"
        )
    payload_files["tombstones/index.json"] = serialize_tombstones_ledger(ledger)

    manifest_lines = []
    payload_bytes = 0
    for rel_path in sorted(payload_files):
        text = payload_files[rel_path]
        payload_bytes += len(text.encode("utf-8"))
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        manifest_lines.append(f"{digest}  data/{rel_path}")
        target = out / "data" / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(target, text)

    bagit_txt = "BagIt-Version: 1.0\nTag-File-Character-Encoding: UTF-8\n"
    bag_info = (
        "Bag-Software-Agent: topicdock\n"
        f"Bagging-Date: {_utc_now()[:10]}\n"
        f"Payload-Oxum: {payload_bytes}.{len(payload_files)}\n"
    )
    manifest_text = "\n".join(manifest_lines) + "\n"
    out.mkdir(parents=True, exist_ok=True)
    atomic_write_text(out / "bagit.txt", bagit_txt)
    atomic_write_text(out / "bag-info.txt", bag_info)
    atomic_write_text(out / "manifest-sha256.txt", manifest_text)
    tag_lines = []
    for name, text in (
        ("bagit.txt", bagit_txt),
        ("bag-info.txt", bag_info),
        ("manifest-sha256.txt", manifest_text),
    ):
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        tag_lines.append(f"{digest}  {name}")
    atomic_write_text(out / "tagmanifest-sha256.txt", "\n".join(tag_lines) + "\n")

    sealed = _publish_exported_oids(store, hop_entries, ledger)
    return {
        "status": "OK", "format": "bagit", "out": str(out), "scope": scope,
        "topics": len(topic_entries), "hops": len(hop_entries),
        "sealed_oids": sealed, "graph": False,
    }


def _export_payload(store, conn, args) -> dict:
    scope = str(getattr(args, "scope", None) or "all")
    if scope == "knowledge":
        raise InvalidInput(
            "topicdock export --scope knowledge 已移除：知识维导出已迁移至 knowledgedock；"
            "topicdock 仅导出 topics/hops（省略 --scope 或使用 --scope topic）"
        )
    out = Path(str(getattr(args, "out", "") or "")).expanduser().resolve()
    fmt = str(getattr(args, "format", None) or "graph")
    if fmt not in ("graph", "bagit"):
        raise InvalidInput(f"未知导出格式: {fmt!r}")
    # 旧文件不得混入新导出包：要求目标目录不存在或为空
    if out.exists():
        if not out.is_dir():
            raise InvalidInput(f"导出目标不是目录: {out}")
        if any(out.iterdir()):
            raise InvalidInput(f"导出目录非空：{out}（请使用空目录）")
    out.mkdir(parents=True, exist_ok=True)
    if fmt == "graph":
        return _export_graph_payload(store, conn, args, out)
    return _export_bagit_payload(store, conn, args, out)


def cmd_export(args) -> tuple[dict, int]:
    """`topicdock export --out <dir> [--scope all|topic] [--format graph|bagit]`（仅导出 topics/hops）。"""
    store, early = _read_command_common(args)
    if early is not None:
        return early
    with store.exclusive_lock():
        conn, _heal = ensure_store_healthy(store)
        assert_no_stuck_tombstone_pending(store)
        try:
            result = _export_payload(store, conn, args)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return result, EXIT_OK


# ---------- topicdock import（manifest 校验 → A 墓碑合并传播 → B 过滤 → C 合流） ----------


def _verify_import_manifest(base_dir: Path) -> set:
    """校验 manifest 并返回已验证文件的绝对路径集（RFC 8493 允许任意空白分隔）。"""
    manifest = base_dir / "manifest-sha256.txt"
    if not manifest.is_file():
        raise InvalidInput("导入包缺少 manifest-sha256.txt")
    root = base_dir.resolve()
    verified: set = set()
    for line in manifest.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        parts = line.split(None, 1)
        if len(parts) != 2 or not parts[1].strip():
            raise InvalidInput(f"manifest 行非法: {line!r}")
        digest, rel_path = parts[0], parts[1].strip()
        if len(digest) != 64 or any(
            char not in "0123456789abcdefABCDEF" for char in digest
        ):
            raise InvalidInput(f"manifest 摘要非法: {line!r}")
        target = (base_dir / rel_path).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            raise InvalidInput(f"manifest 路径越界: {rel_path}")
        if not target.is_file():
            raise InvalidInput(f"manifest 指向缺失文件: {rel_path}")
        actual = hashlib.sha256(target.read_bytes()).hexdigest()
        if actual != digest.lower():
            raise InvalidInput(f"manifest 校验失败: {rel_path}")
        verified.add(target)
    if not verified:
        raise InvalidInput("manifest 为空")
    return verified


def _reject_unlisted_payload(base_dir: Path, root: Path, verified: set) -> None:
    """全量对账：bagit 递归校验 `data/`，graph 递归校验 payload root。

    拒绝任何未列入 manifest 的文件（防额外/stale 文件免 digest 生效，满足
    RFC 8493 §2.1.3/§3 完整 bag）；graph 仅豁免 manifest 自身。
    """
    base = base_dir.resolve()
    if root.resolve() != base:
        for path in root.rglob("*"):
            if path.is_file() and path.resolve() not in verified:
                raise InvalidInput(
                    f"导入包含未列入 manifest 的文件: "
                    f"{path.relative_to(root)}"
                )
        return
    allowed = {(base_dir / "manifest-sha256.txt").resolve()}
    for path in base_dir.rglob("*"):
        if not path.is_file():
            continue
        resolved = path.resolve()
        if resolved in verified or resolved in allowed:
            continue
        raise InvalidInput(
            f"导入包含未列入 manifest 的文件: {path.relative_to(base_dir)}"
        )


def _import_payload_root(base_dir: Path) -> Path:
    data_dir = base_dir / "data"
    return data_dir if data_dir.is_dir() else base_dir


def _read_import_ledger(root: Path) -> dict:
    """严格读取导入包墓碑台账：与本地 `read_tombstones_ledger` 同口径失败关闭。

    版本必须是 `int` 且严格 `== 1`（`True == 1` 被拒绝），每条 entry 必须是对象；
    任何非法条目都不得被静默过滤后继续导入。
    """
    path = root / "tombstones" / "index.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InvalidInput(f"导入包墓碑台账损坏: {exc}")
    if not isinstance(data, dict):
        raise InvalidInput("导入包墓碑台账结构非法")
    version = data.get("v")
    if isinstance(version, bool) or not isinstance(version, int) or version != 1:
        raise InvalidInput("导入包墓碑台账版本非法")
    raw = data.get("tombstones", {})
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise InvalidInput("导入包墓碑台账结构非法")
    out: dict = {}
    for uid, entry in raw.items():
        if not isinstance(entry, dict):
            raise InvalidInput(f"导入包墓碑条目非对象: {uid}")
        out[str(uid)] = entry
    return out


def _read_import_topics(root: Path, verified: set) -> tuple[list, dict]:
    topics: list = []
    hops: dict = {}
    hops_dir = root / "hops"
    if hops_dir.is_dir():
        for path in sorted(hops_dir.glob("*.md")):
            if path.resolve() not in verified:
                continue
            try:
                hops[path.name] = path.read_text(encoding="utf-8")
            except OSError:
                continue
    for path in sorted((root / "topics").glob("*.md")) if (root / "topics").is_dir() else []:
        if path.resolve() not in verified:
            continue
        try:
            text = path.read_text(encoding="utf-8")
            doc = parse_topic_md(text)
        except (OSError, ValueError, TypeError):
            continue
        topics.append((str(doc.topic_id), text, str(doc.head_hop)))
    return topics, hops


def _head_hop_oid(hops: dict, head_hop: str):
    if not head_hop:
        return None
    text = hops.get(hop_file_name(str(head_hop)))
    if text is None:
        return None
    try:
        return compute_hop_oid(parse_hop_md(text))
    except (ValueError, TypeError):
        return None


def _count_import_knowledge_files(root: Path, verified: set) -> int:
    """遗留双维导入包中列入 manifest 的 `knowledge/*.md` 文件数（跳过，绝不读取）。"""
    directory = root / "knowledge"
    if not directory.is_dir():
        return 0
    count = 0
    for path in sorted(directory.glob("*.md")):
        if path.resolve() in verified:
            count += 1
    return count


def _build_propagation_plan(store, conn, ledger: dict) -> list:
    """步骤 A 计划：合并后墓碑覆盖的本地存活 Topic 的确定性传播清单。"""
    plan: list = []
    # Topic 传播：head hop_oid 命中任一墓碑 covered_oids → 级联删除
    for row in conn.execute(
        "SELECT topic_id, head_hop FROM topics"
    ).fetchall():
        topic_id = str(row["topic_id"])
        reachable = _reachable_hops(store, str(row["head_hop"]))
        if reachable is None:
            continue
        head_loaded = reachable.get(str(row["head_hop"]))
        head_oid = None
        if head_loaded is not None:
            try:
                head_oid = compute_hop_oid(head_loaded.hop)
            except ValueError:
                head_oid = None
        if not _tombstone_blocks_topic(ledger, head_oid):
            continue
        cascade = plan_cascade(conn, store, [topic_id])
        dead_hops = []
        for hop_id in cascade.dead_hops:
            hop_path = store.hops_dir / hop_file_name(hop_id)
            dead_hops.append(
                {
                    "path": _pending_rel_path(store, hop_path),
                    "expected_sha": file_sha256(hop_path),
                }
            )
        md_path = store.topics_dir / f"{topic_id}.md"
        plan.append(
            {
                "kind": "topic", "topic_id": topic_id, "action": "delete_topic",
                "md_path": _pending_rel_path(store, md_path),
                "expected_md_sha": file_sha256(md_path),
                "dead_hops": dead_hops,
            }
        )
    return plan


def _import_payload(store, conn, args) -> dict:
    base_dir = Path(str(getattr(args, "from_dir", "") or "")).expanduser().resolve()
    if not base_dir.is_dir():
        raise InvalidInput(f"导入源目录不存在: {base_dir}")
    dry_run = bool(getattr(args, "dry_run", False))
    verified = _verify_import_manifest(base_dir)
    manifest_verified = len(verified)
    root = _import_payload_root(base_dir)
    _reject_unlisted_payload(base_dir, root, verified)
    incoming_ledger = _read_import_ledger(root)
    skipped_legacy_knowledge_files = _count_import_knowledge_files(root, verified)
    incoming_topics, incoming_hops = _read_import_topics(root, verified)

    local_ledger = read_tombstone_ledger_strict(store)
    merged_ledger = dict(local_ledger)
    for uid, entry in incoming_ledger.items():
        merged_ledger[uid] = _merge_tombstone_entry(merged_ledger.get(uid), entry)

    if dry_run:
        return {
            "status": "OK", "from": str(base_dir), "dry_run": True,
            "manifest_verified": manifest_verified,
            "tombstones_merged": len(merged_ledger),
            "incoming_knowledge": [],
            "incoming_topics": [topic_id for topic_id, _t, _h in incoming_topics],
            "skipped_legacy_knowledge_files": skipped_legacy_knowledge_files,
        }

    store.ensure_gitignore()
    propagation_plan = _build_propagation_plan(store, conn, merged_ledger)
    if propagation_plan:
        # 台账与文件传播的可重放边界：commit 前落盘 v:2 计划，失败后由统一恢复收敛
        write_tombstone_pending(
            store,
            {
                "v": _TOMBSTONE_PENDING_VERSION,
                "op": "import_propagate",
                "ledger": merged_ledger,
                "expected_ledger_sha": file_sha256(store.tombstones_path),
                "target_ledger_sha": sha256_text(
                    serialize_tombstones_ledger(merged_ledger)
                ),
                "plan": propagation_plan,
            },
        )
    ledger_changed = merged_ledger != local_ledger
    if ledger_changed:
        write_tombstone_ledger(store, merged_ledger)

    quarantine_reports: list = []
    (
        deleted_locally,
        quarantined_locally,
        local_blocked,
        local_reports,
    ) = execute_propagation_plan(store, conn, propagation_plan)
    quarantine_reports.extend(local_reports)
    blocked_by_tombstone = list(dict.fromkeys(local_blocked))

    topics_imported: list = []
    topics_skipped: list = []
    for topic_id, text, head_hop in incoming_topics:
        head_oid = _head_hop_oid(incoming_hops, head_hop)
        if _tombstone_blocks_topic(merged_ledger, head_oid):
            topics_skipped.append(topic_id)
            continue
        if conn.execute(
            "SELECT 1 FROM topics WHERE topic_id=?", (topic_id,)
        ).fetchone() is not None:
            topics_skipped.append(topic_id)
            continue
        topic_path = store.topics_dir / f"{topic_id}.md"
        topic_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(topic_path, text)
        for name, hop_text in incoming_hops.items():
            hop_path = store.hops_dir / name
            if not hop_path.is_file():
                hop_path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_text(hop_path, hop_text)
        topics_imported.append(topic_id)

    return {
        "imported": [], "fast_forwarded": [], "merged": [], "skipped": [],
        "status": "OK", "from": str(base_dir), "dry_run": False,
        "manifest_verified": manifest_verified,
        "tombstones_merged": len(merged_ledger),
        "skipped_legacy_knowledge_files": skipped_legacy_knowledge_files,
        "deleted_locally": deleted_locally,
        "quarantined_locally": quarantined_locally,
        "blocked_by_tombstone": blocked_by_tombstone,
        "quarantine_reports": quarantine_reports,
        "topics_imported": topics_imported,
        "topics_skipped": topics_skipped,
    }


def cmd_import(args) -> tuple[dict, int]:
    """`topicdock import --from <dir> [--dry-run]`：校验 → 墓碑合并传播 → 过滤 → 确定性合流。"""
    store, early = _read_command_common(args)
    if early is not None:
        return early
    with store.exclusive_lock():
        conn, _heal = ensure_store_healthy(store)
        assert_no_stuck_tombstone_pending(store)
        try:
            result = _import_payload(store, conn, args)
            changed = not result.get("dry_run")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()
        if changed:
            rebuild_db_from_markdown(store, _skip_pending=True)
            (store.root / _TOMBSTONE_PENDING_NAME).unlink(missing_ok=True)
            result["rebuilt"] = True
    return result, EXIT_OK
