# ===================== L5: Commands =====================
"""L5: 命令实现层 —— 本里程碑仅 cmd_init；save/match 等由后续里程碑填充。"""


def cmd_init(args: argparse.Namespace) -> tuple[dict, int]:
    """`td init --scope global|local [--path <dir>]` —— 幂等初始化 store。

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
    (store / "knowledge").mkdir(exist_ok=True)
    (store / "k_revs").mkdir(exist_ok=True)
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
    undo_op_type=None, undo_extra=None, knowledge_plan=None,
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
    # F1 有序落盘：krev → knowledge md → hop 分片 → topic md（提交点）
    knowledge_fragment = _write_knowledge_plan(store, conn, knowledge_plan or [])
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
    rewrite_topic_knowledge_refs(conn, topic_id, header)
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
    _merge_knowledge_undo(undo_payload, knowledge_fragment)
    push_undo(
        conn, undo_op_type or ("amend" if amend_meta else "save"),
        payload_summary, undo_payload,
    )
    return {
        "md_text": md_text, "hop_sha": hop_sha, "delta": delta, "doc": doc,
        "knowledge": knowledge_fragment["knowledge"],
        "deferred": knowledge_fragment["deferred"],
        "wm_extensions": knowledge_fragment["wm_extensions"],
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


def _save_new_topic(store, conn, payload, topic_id, actor, model,
                    knowledge_entries=None):
    """场景 1：base_hop=null 首次建档。"""
    doc = TopicDoc(topic_id=topic_id, title=str(payload.get("title") or topic_id))
    _counters, allocate = _make_allocator(conn, topic_id, doc)
    blocks = _normalize_mutations(
        conn, topic_id, doc, ReplayedChain(doc=doc), payload.get("mutations") or [], allocate
    )
    knowledge_plan = _prepare_knowledge_plan(
        store, conn, knowledge_entries, amend_default=False, force_merge=False,
        actor=actor, model=model,
    )
    knowledge_refs = _resolve_knowledge_refs(conn, {}, payload, knowledge_plan)
    header = _hop_trace_header({
        "v": 1, "hop_id": "H000", "topic_origin": topic_id,
        "title": doc.title, "parents": [],
        "session_id": str(payload.get("session_id", "")),
        "created_at": _utc_now(),
        "summary": str(payload.get("summary", "")),
        "next_focus": str(payload.get("next_focus", "")),
        "artifacts": _normalize_artifacts(payload.get("artifacts"), None),
    }, actor, model)
    _set_knowledge_refs_header(header, knowledge_refs)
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
        knowledge_plan=knowledge_plan,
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
    if committed["knowledge"]:
        result["knowledge"] = committed["knowledge"]
    if committed["wm_extensions"]:
        result["_wm_extensions"] = list(committed["wm_extensions"])
    if committed["deferred"]:
        result["_deferred"] = list(committed["deferred"])
    return result


def _save_amend(store, conn, payload, topic_id, row, chain, rep, counters_allocate,
                model, actor, force_merge=False):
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
    knowledge_plan = _prepare_knowledge_plan(
        store, conn, payload.get("knowledge_mutations"), amend_default=True,
        force_merge=force_merge, actor=actor, model=model,
    )
    knowledge_refs = _resolve_knowledge_refs(
        conn, head_loaded.hop.header, payload, knowledge_plan
    )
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
    _set_knowledge_refs_header(new_header, knowledge_refs)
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
    if knowledge_plan:
        pending_data["k_entries"] = [
            {
                "k_slug": item["k_slug"],
                "k_uid": item["k_uid"],
                "old_rev_oid": item["old_rev_oid"],
                "new_rev_oid": item["new_rev_oid"],
                "expected_md_sha": item["md_sha"],
            }
            for item in knowledge_plan
        ]
    atomic_write_text(pending_path, json.dumps(pending_data))
    old_hop_text = head_loaded.path.read_text(encoding="utf-8")
    md_path = store.topics_dir / f"{topic_id}.md"
    old_md_text = md_path.read_text(encoding="utf-8")
    # F1 有序落盘：krev → knowledge md → hop 分片 → topic md
    knowledge_fragment = _write_knowledge_plan(store, conn, knowledge_plan)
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
    rewrite_topic_knowledge_refs(conn, topic_id, new_header)
    refresh_match_index(conn, topic_id, rep2.doc, sha256_text(md_text))
    undo_payload = {
        "pre_files": {str(md_path): old_md_text, str(head_loaded.path): old_hop_text},
        "post_hashes": {
            str(md_path): sha256_text(md_text), str(head_loaded.path): new_sha,
        },
        "old_row": _save_row_dict(row), "created": [], "new_hop": head,
        "amend": True, "old_head": head, "old_hop_sha": head_loaded.sha,
    }
    _merge_knowledge_undo(undo_payload, knowledge_fragment)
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
        "_deferred": [pending_path, *knowledge_fragment["deferred"]],
    }
    if knowledge_fragment["knowledge"]:
        result["knowledge"] = knowledge_fragment["knowledge"]
    if knowledge_fragment["wm_extensions"]:
        result["_wm_extensions"] = list(knowledge_fragment["wm_extensions"])
    return result


def _save_fork(store, conn, payload, topic_id, row, chain, rep, base_hop, fork_as,
               actor, model, knowledge_entries=None):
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
    knowledge_plan = _prepare_knowledge_plan(
        store, conn, knowledge_entries, amend_default=False, force_merge=False,
        actor=actor, model=model,
    )
    knowledge_refs = _resolve_knowledge_refs(
        conn, base_header, payload, knowledge_plan
    )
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
    _set_knowledge_refs_header(header, knowledge_refs)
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
        knowledge_plan=knowledge_plan,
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
    if committed["knowledge"]:
        result["knowledge"] = committed["knowledge"]
    if committed["wm_extensions"]:
        result["_wm_extensions"] = list(committed["wm_extensions"])
    if committed["deferred"]:
        result["_deferred"] = list(committed["deferred"])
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


# ---------- 知识写路径（design C2/F1、§3.1.1、§3.2、§3.4.1.4） ----------

_K_SECTION_KEYS = frozenset({"sec_id", "title", "role", "insight", "body", "examples"})
_K_EXAMPLE_KEYS = frozenset({"title", "scenario", "takeaway"})
_K_RELATION_KEYS = frozenset({"type", "target_slug", "target_uid", "note"})
# 写时新增关系类型白名单（精确、无空白；存量/孤儿文档的其它类型按 diff-only 原样通过）
_K_RELATION_TYPES = frozenset({"requires", "extends", "contrasts", "related"})
_K_ORIGIN_KEYS = frozenset({"topic_id", "topic_uid", "summary"})
_K_DOC_KEYS = frozenset({
    "title", "domain", "aliases", "summary", "valid_for", "relations",
    "origin_topics", "absorbed_uids",
})
# k save 载荷键白名单（身份/CAS/恢复/变更四类 + 作者上下文）
_KNOWLEDGE_SAVE_KEYS = frozenset({
    "k_slug", "k_uid", "base_rev_oid", "base_sha", "recover_uid", "amend",
    "title", "domain", "aliases", "summary", "valid_for", "relations",
    "origin_topics", "absorbed_uids", "sections", "mutations", "actor", "model",
})
_K_MUTATION_KEYS = frozenset({
    "upsert_section", "delete_section", "reorder_sections", "patch_meta",
})
# patch_meta 仅允许可读字段；身份与代数键由引擎计算，禁止载荷篡改。
_K_PATCH_META_KEYS = frozenset({
    "title", "domain", "aliases", "summary", "valid_for", "relations",
    "origin_topics", "absorbed_uids",
})
_KNOWLEDGE_UID_RE = re.compile(r"^[0-9a-f]{32}$")
_KNOWLEDGE_OID_RE = re.compile(r"^v1:[0-9a-f]{64}$")


def _parse_knowledge_sections_payload(value, label: str) -> list:
    """校验并规范化 `sections` / `upsert_section` 的章节对象列表。"""
    if not isinstance(value, list):
        raise InvalidInput(f"{label} 必须是数组")
    sections = []
    seen: set = set()
    for index, raw in enumerate(value):
        if not isinstance(raw, dict):
            raise InvalidInput(f"{label}[{index}] 必须是对象")
        unknown = sorted(set(raw) - _K_SECTION_KEYS)
        if unknown:
            raise InvalidInput(f"{label}[{index}] 未知字段: {', '.join(unknown)}")
        # 原始值先校验再使用（不 strip）：首尾空白/尾随换行一律拒绝；
        # fullmatch 硬校验（严禁 match/search 放行尾随换行）。
        raw_sec_id = raw.get("sec_id")
        if not isinstance(raw_sec_id, str) or not raw_sec_id:
            raise InvalidInput(f"{label}[{index}] 缺少 sec_id")
        if _KNOWLEDGE_SEC_ID_RE.fullmatch(raw_sec_id) is None:
            raise InvalidInput(f"{label}[{index}] sec_id 非法: {raw_sec_id!r}")
        raw_role = raw.get("role")
        if not isinstance(raw_role, str) or _KNOWLEDGE_ROLE_RE.fullmatch(raw_role) is None:
            raise InvalidInput(f"{label}[{index}] role 非法: {raw_role!r}")
        sec_id = raw_sec_id
        if sec_id in seen:
            raise InvalidInput(f"{label} 章节 sec_id 重复: {sec_id}")
        seen.add(sec_id)
        examples = raw.get("examples", []) or []
        if not isinstance(examples, list):
            raise InvalidInput(f"{label}[{index}] examples 必须是数组")
        for exam_index, example in enumerate(examples):
            if not isinstance(example, dict):
                raise InvalidInput(
                    f"{label}[{index}].examples[{exam_index}] 必须是对象"
                )
            unknown = sorted(set(example) - _K_EXAMPLE_KEYS)
            if unknown:
                raise InvalidInput(
                    f"{label}[{index}].examples[{exam_index}] 未知字段: "
                    f"{', '.join(unknown)}"
                )
        sections.append(
            {
                "sec_id": sec_id,
                "title": raw.get("title", ""),
                "role": raw_role,
                "insight": raw.get("insight", ""),
                "body": raw.get("body", ""),
                "examples": examples,
            }
        )
    return sections


def _validate_knowledge_relations(value) -> None:
    if not isinstance(value, list):
        raise InvalidInput("knowledge relations 必须是数组")
    for index, relation in enumerate(value):
        if not isinstance(relation, dict):
            raise InvalidInput(f"knowledge relations[{index}] 必须是对象")
        unknown = sorted(set(relation) - _K_RELATION_KEYS)
        if unknown:
            raise InvalidInput(
                f"knowledge relations[{index}] 未知字段: {', '.join(unknown)}"
            )
        if not str(relation.get("type", "")):
            raise InvalidInput(f"knowledge relations[{index}] 缺少 type")
        if _KNOWLEDGE_UID_RE.fullmatch(str(relation.get("target_uid", ""))) is None:
            raise InvalidInput(
                f"knowledge relations[{index}] target_uid 必须是 32-hex"
            )


def _validate_knowledge_origins(value) -> None:
    if not isinstance(value, list):
        raise InvalidInput("knowledge origin_topics 必须是数组")
    for index, origin in enumerate(value):
        if not isinstance(origin, dict):
            raise InvalidInput(f"knowledge origin_topics[{index}] 必须是对象")
        unknown = sorted(set(origin) - _K_ORIGIN_KEYS)
        if unknown:
            raise InvalidInput(
                f"knowledge origin_topics[{index}] 未知字段: {', '.join(unknown)}"
            )
        if _TOPIC_ID_RE.fullmatch(str(origin.get("topic_id", ""))) is None:
            raise InvalidInput(
                f"knowledge origin_topics[{index}] topic_id 非法"
            )
        if _KNOWLEDGE_UID_RE.fullmatch(str(origin.get("topic_uid", ""))) is None:
            raise InvalidInput(
                f"knowledge origin_topics[{index}] topic_uid 必须是 32-hex"
            )


def _validate_knowledge_mutations(value) -> None:
    """`mutations` 四 op 白名单与 patch_meta 计算键守卫（写前内存校验）。"""
    if not isinstance(value, dict):
        raise InvalidInput("knowledge mutations 必须是对象")
    unknown = sorted(set(value) - _K_MUTATION_KEYS)
    if unknown:
        raise InvalidInput(f"未知 knowledge mutation: {unknown[0]}")
    if value.get("upsert_section") is not None:
        upserts = value["upsert_section"]
        _parse_knowledge_sections_payload(
            upserts if isinstance(upserts, list) else [upserts],
            "upsert_section",
        )
    if value.get("delete_section") is not None:
        delete_value = value["delete_section"]
        values = delete_value if isinstance(delete_value, list) else [delete_value]
        for sec_id in values:
            if not str(sec_id):
                raise InvalidInput("delete_section 的 sec_id 不能为空")
    if value.get("reorder_sections") is not None:
        reorder = value["reorder_sections"]
        if not isinstance(reorder, list):
            raise InvalidInput("reorder_sections 必须是数组")
        if any(not str(sec_id) for sec_id in reorder):
            raise InvalidInput("reorder_sections 的 sec_id 不能为空")
    patch = value.get("patch_meta")
    if patch is not None:
        if not isinstance(patch, dict):
            raise InvalidInput("patch_meta 必须是对象")
        forbidden = sorted(set(patch) - _K_PATCH_META_KEYS)
        if forbidden:
            raise InvalidInput(f"patch_meta 不允许的键: {forbidden[0]}")
        if "relations" in patch:
            _validate_knowledge_relations(patch["relations"])
        if "origin_topics" in patch:
            _validate_knowledge_origins(patch["origin_topics"])
        aliases = patch.get("aliases")
        if aliases is not None and (
            not isinstance(aliases, list)
            or any(not isinstance(alias, str) for alias in aliases)
        ):
            raise InvalidInput("patch_meta.aliases 必须是字符串数组")


def _validate_knowledge_payload(payload: dict) -> dict:
    """k save 载荷键白名单 + 类型/互斥 + 计算键守卫（构造 KnowledgeDoc 前置）。"""
    if not isinstance(payload, dict):
        raise InvalidInput("knowledge 载荷必须是 JSON 对象")
    unknown = sorted(set(payload) - _KNOWLEDGE_SAVE_KEYS)
    if unknown:
        raise InvalidInput(f"知识载荷未知字段: {', '.join(unknown)}")
    base_rev_oid = payload.get("base_rev_oid")
    if base_rev_oid not in (None, ""):
        if not isinstance(base_rev_oid, str) or _KNOWLEDGE_OID_RE.fullmatch(
            base_rev_oid
        ) is None:
            raise InvalidInput(f"base_rev_oid 非法: {base_rev_oid!r}")
    base_sha = payload.get("base_sha")
    if base_sha not in (None, "") and (
        not isinstance(base_sha, str) or len(base_sha) < 12
    ):
        raise InvalidInput("base_sha 必须是 ≥12 位十六进制前缀或完整 64-hex")
    recover_uid = payload.get("recover_uid")
    if recover_uid is not None:
        if not isinstance(recover_uid, str) or _KNOWLEDGE_UID_RE.fullmatch(
            recover_uid
        ) is None:
            raise InvalidInput("recover_uid 必须是 32-hex")
        if base_rev_oid not in (None, ""):
            raise InvalidInput("recover_uid 与 base_rev_oid 不能同时提供")
    if payload.get("amend") is not None and not isinstance(payload["amend"], bool):
        raise InvalidInput("amend 必须是布尔值")
    k_uid = payload.get("k_uid")
    if k_uid is not None and (
        not isinstance(k_uid, str) or _KNOWLEDGE_UID_RE.fullmatch(k_uid) is None
    ):
        raise InvalidInput("k_uid 必须是 32-hex")
    k_slug = payload.get("k_slug")
    if k_slug is not None and (
        not isinstance(k_slug, str)
        or re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", k_slug) is None
    ):
        raise InvalidInput(f"k_slug 非法: {k_slug!r}")
    aliases = payload.get("aliases")
    if aliases is not None and (
        not isinstance(aliases, list)
        or any(not isinstance(alias, str) for alias in aliases)
    ):
        raise InvalidInput("aliases 必须是字符串数组")
    if payload.get("relations") is not None:
        _validate_knowledge_relations(payload["relations"])
    if payload.get("origin_topics") is not None:
        _validate_knowledge_origins(payload["origin_topics"])
    if payload.get("sections") is not None:
        _parse_knowledge_sections_payload(payload["sections"], "sections")
    if payload.get("mutations") is not None:
        _validate_knowledge_mutations(payload["mutations"])
    return payload


def _clone_sections(sections) -> list:
    """章节深拷贝（承载纯内存计划；不依赖 copy 模块）。"""
    return [
        KnowledgeSection(
            sec_id=str(section.sec_id),
            title=str(section.title),
            role=str(section.role),
            insight=str(section.insight),
            body=str(section.body),
            examples=[dict(example) for example in section.examples],
        )
        for section in sections
    ]


def _section_fingerprint(section) -> tuple:
    return (
        str(section.sec_id),
        str(section.title),
        str(section.role),
        str(section.insight),
        str(section.body),
        tuple(
            (
                str(example.get("title", "")),
                str(example.get("scenario", "")),
                str(example.get("takeaway", "")),
            )
            for example in section.examples
        ),
    )


def _knowledge_doc_fingerprint(doc) -> tuple:
    return tuple(_section_fingerprint(section) for section in doc.sections)


def _knowledge_stale_payload(slug, row, base_rev_oid, base_sha) -> dict:
    payload = {
        "status": "STALE_BASE",
        "scope": "knowledge",
        "k_slug": slug,
        "current_rev_oid": str(row["head_rev_oid"]) if row is not None else None,
        "current_sha": str(row["md_sha256"]) if row is not None else None,
        "base_rev_oid": base_rev_oid or None,
        "base_sha": base_sha or None,
    }
    if row is not None:
        payload["current_rev_seq"] = int(row["rev_seq"])
        payload["current_title"] = str(row["title"])
        payload["last_actor"] = str(row["last_actor"])
    return payload


def _load_knowledge_md(store, row) -> KnowledgeDoc:
    """读取并自校验当前知识 md（写前基态；缺失/失配 → InvalidInput）。"""
    md_path = store.knowledge_dir / f"{row['k_slug']}.md"
    try:
        doc = parse_knowledge_md(md_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise InvalidInput(
            f"知识 md 不可读或损坏（请先运行 doctor）: {row['k_slug']}: {exc}"
        )
    if (
        str(doc.k_uid) != str(row["k_uid"])
        or str(doc.head_rev_oid) != str(row["head_rev_oid"])
        or compute_krev_oid(doc) != str(row["head_rev_oid"])
    ):
        raise InvalidInput(f"知识 md 与索引失步（请先运行 doctor）: {row['k_slug']}")
    return doc


def _apply_knowledge_doc_fields(doc, payload: dict) -> None:
    for key in _K_DOC_KEYS:
        if key in payload and payload[key] is not None:
            setattr(doc, key, payload[key])


def _build_knowledge_doc(
    payload: dict, old_doc, *, rev_seq: int, parent_oids, ancestor_oids,
    absorb_default=None, actor: str, model: str,
) -> KnowledgeDoc:
    """纯内存构造 KnowledgeDoc（新文档 / 修订 / amend / recover 共用）。"""
    if old_doc is not None:
        doc = KnowledgeDoc(
            schema_version=SUPPORTED_SCHEMA_VERSION,
            k_uid=str(old_doc.k_uid),
            k_slug=str(old_doc.k_slug),
            rev_seq=int(rev_seq),
            title=str(old_doc.title),
            domain=str(old_doc.domain),
            aliases=list(old_doc.aliases),
            summary=str(old_doc.summary),
            valid_for=str(old_doc.valid_for),
            parent_oids=[str(oid) for oid in parent_oids],
            ancestor_oids=[str(oid) for oid in ancestor_oids],
            absorbed_uids=list(old_doc.absorbed_uids),
            sec_last_rev=dict(old_doc.sec_last_rev),
            updated_at=_utc_now(),
            last_actor=actor,
            last_model=model,
            relations=list(old_doc.relations),
            origin_topics=list(old_doc.origin_topics),
            sections=_clone_sections(old_doc.sections),
            frontmatter_extra=dict(old_doc.frontmatter_extra),
        )
    else:
        doc = KnowledgeDoc(
            schema_version=SUPPORTED_SCHEMA_VERSION,
            k_uid=str(payload.get("k_uid", "")),
            k_slug=str(payload.get("k_slug", "")),
            rev_seq=int(rev_seq),
            title="",
            domain="",
            aliases=[],
            summary="",
            valid_for="",
            parent_oids=[str(oid) for oid in parent_oids],
            ancestor_oids=[str(oid) for oid in ancestor_oids],
            absorbed_uids=[],
            sec_last_rev={},
            updated_at=_utc_now(),
            last_actor=actor,
            last_model=model,
            relations=[],
            origin_topics=[],
            sections=[],
        )
    _apply_knowledge_doc_fields(doc, payload)
    if absorb_default is not None and "absorbed_uids" not in payload:
        doc.absorbed_uids = list(absorb_default)
    if payload.get("sections") is not None:
        doc.sections = [
            KnowledgeSection(
                sec_id=item["sec_id"],
                title=str(item["title"]),
                role=str(item["role"]),
                insight=str(item["insight"]),
                body=str(item["body"]),
                examples=[dict(example) for example in item["examples"]],
            )
            for item in _parse_knowledge_sections_payload(
                payload["sections"], "sections"
            )
        ]
    if payload.get("mutations") is not None:
        apply_krev_mutations(doc, payload["mutations"])
    return doc


def _relation_roundtrip_key(relation) -> tuple:
    """关系的落盘往返键：type/target_slug/target_uid/note 四元组。"""
    data = relation if isinstance(relation, dict) else {}
    return (
        str(data.get("type", "")),
        str(data.get("target_slug", "")),
        str(data.get("target_uid", "")),
        str(data.get("note", "") or ""),
    )


def _assert_knowledge_relation_roundtrip(candidate, normalized) -> None:
    """候选关系必须逐条经 render/parse 无损往返，否则写前失败（零写盘）。

    L2 落盘语法只回读 `[a-z0-9_]+` 类型与非空 target_slug（`20_l2_codec.py`），
    大写/连字符/首尾空白等类型会在归一化时静默消失；`compute_krev_oid` 自身
    也先经同一归一化，因此这类丢失不会表现为 OID 漂移，必须在此显式拦截。
    """
    candidate_keys = [_relation_roundtrip_key(relation) for relation in candidate]
    normalized_keys = [_relation_roundtrip_key(relation) for relation in normalized]
    if candidate_keys == normalized_keys:
        return
    for index, key in enumerate(candidate_keys):
        if index >= len(normalized_keys) or normalized_keys[index] != key:
            raise InvalidInput(
                "knowledge 关系无法无损落盘（type 仅允许 [a-z0-9_]+、target_slug "
                f"非空）: type={key[0]!r} target_uid={key[2]}"
            )
    raise InvalidInput("knowledge 关系回合失真")


def _finalize_knowledge_doc(doc, old_doc, *, rev_seq: int) -> tuple:
    """限长/粒度校验 → 17 键 oid → 章节 rev → 归一化 md 与 krev 分片。"""
    seen: set = set()
    for section in doc.sections:
        if section.sec_id in seen:
            raise InvalidInput(f"knowledge 章节 sec_id 重复: {section.sec_id}")
        seen.add(section.sec_id)
    doc.rev_seq = int(rev_seq)
    validate_knowledge_doc(doc)
    new_oid = compute_krev_oid(doc)
    doc.head_rev_oid = new_oid
    old_by_id = (
        {section.sec_id: section for section in old_doc.sections}
        if old_doc is not None else {}
    )
    old_revs = old_doc.sec_last_rev if old_doc is not None else {}
    section_revs: dict = {}
    for section in doc.sections:
        unchanged = (
            old_doc is not None
            and section.sec_id in old_by_id
            and _section_fingerprint(old_by_id[section.sec_id])
            == _section_fingerprint(section)
        )
        if unchanged and section.sec_id in old_revs:
            entry = old_revs[section.sec_id]
            section_revs[section.sec_id] = {
                "rev_oid": str(entry.get("rev_oid", "")),
                "rev_seq": int(entry.get("rev_seq", 0)),
            }
        else:
            section_revs[section.sec_id] = {
                "rev_oid": new_oid,
                "rev_seq": int(rev_seq),
            }
    doc.sec_last_rev = section_revs
    normalized = parse_knowledge_md(render_knowledge_md(doc))
    if str(normalized.head_rev_oid) != new_oid:
        raise InvalidInput("knowledge 17 键回合恒等校验失败")
    _assert_knowledge_relation_roundtrip(doc.relations, normalized.relations)
    md_text = render_knowledge_md(normalized)
    krev_header = {
        "v": SUPPORTED_SCHEMA_VERSION,
        "k_uid": normalized.k_uid,
        "k_slug": normalized.k_slug,
        "rev_seq": normalized.rev_seq,
        "head_rev_oid": normalized.head_rev_oid,
        "base_rev_oid": (
            old_doc.head_rev_oid if old_doc is not None else ""
        ),
        "title": normalized.title,
        "domain": normalized.domain,
        "aliases": list(normalized.aliases),
        "summary": normalized.summary,
        "valid_for": normalized.valid_for,
        "parent_oids": list(normalized.parent_oids),
        "ancestor_oids": list(normalized.ancestor_oids),
        "absorbed_uids": list(normalized.absorbed_uids),
        "sec_last_rev": dict(normalized.sec_last_rev),
        "updated_at": normalized.updated_at,
        "last_actor": normalized.last_actor,
        "last_model": normalized.last_model,
        "relations": list(normalized.relations),
        "origin_topics": list(normalized.origin_topics),
    }
    krev_text = render_krev_md(
        KRevDelta(header=krev_header, sections=_clone_sections(normalized.sections))
    )
    return normalized, md_text, krev_text, new_oid


def _validate_corrupt_lineage(doc, path) -> None:
    """无墓碑 `.corrupt` 恢复前的血统校验（rev_seq/OID/ancestor 上限/节级修订）。

    隔离稿可能被外部篡改；可解析不等于血统合法。非法时明确 INVALID_INPUT，
    绝不把非法代数或畸形 OID 写入恢复后的文档。
    """
    if int(doc.rev_seq) < 1:
        raise InvalidInput(
            f"隔离稿 {path.name} 的 rev_seq 非法: {doc.rev_seq}（必须 >= 1）"
        )
    if _KNOWLEDGE_OID_RE.fullmatch(str(doc.head_rev_oid)) is None:
        raise InvalidInput(
            f"隔离稿 {path.name} 的 head_rev_oid 非法: {doc.head_rev_oid!r}"
        )
    for field in ("parent_oids", "ancestor_oids"):
        for index, oid in enumerate(getattr(doc, field)):
            if _KNOWLEDGE_OID_RE.fullmatch(str(oid)) is None:
                raise InvalidInput(
                    f"隔离稿 {path.name} 的 {field}[{index}] OID 非法: {oid!r}"
                )
    if len(doc.ancestor_oids) > 16:
        raise InvalidInput(
            f"隔离稿 {path.name} 的 ancestor_oids 超过 16 条上限: "
            f"{len(doc.ancestor_oids)}"
        )
    for sec_id, entry in doc.sec_last_rev.items():
        if not isinstance(entry, dict):
            raise InvalidInput(
                f"隔离稿 {path.name} 的 sec_last_rev[{sec_id}] 必须是对象"
            )
        if _KNOWLEDGE_OID_RE.fullmatch(str(entry.get("rev_oid", ""))) is None:
            raise InvalidInput(
                f"隔离稿 {path.name} 的 sec_last_rev[{sec_id}].rev_oid 非法"
            )
        if type(entry.get("rev_seq")) is not int or int(entry["rev_seq"]) < 1:
            raise InvalidInput(
                f"隔离稿 {path.name} 的 sec_last_rev[{sec_id}].rev_seq 非法"
            )


def _prepare_knowledge_entry(store, conn, payload: dict, *, amend_default: bool,
                             force_merge: bool, actor: str, model: str) -> dict:
    """单条 knowledge mutation 的纯内存预校验与计划（失败 0 写盘）。"""
    _validate_knowledge_payload(payload)
    old_doc = None
    old_row = None
    old_md_text = None
    md_path = None
    krev_path = None
    remove_tombstone_uid = None
    corrupt_paths: list = []
    recover_corrupt_path = None
    recover_corrupt_text = None
    recover_uid = payload.get("recover_uid")
    # C1a：请求值只解析一次，全程复用；封板降级仅在「既有文档修订」分支翻转，
    # 新建文档与 recover_uid 路径保持请求值的既有语义（响应/ journal / undo op）。
    amend_effective = bool(payload.get("amend", amend_default))
    degraded = False

    if recover_uid is not None:
        ledger, is_corrupt = read_tombstones_ledger(store)
        if is_corrupt:
            raise InvalidInput(
                "墓碑台账损坏（失败关闭）：请修复或删除 tombstones/index.json"
            )
        tombstone = ledger.get(str(recover_uid))
        if isinstance(tombstone, dict):
            if payload.get("k_uid") not in (None, "", str(recover_uid)):
                raise InvalidInput("recover_uid 与载荷 k_uid 不一致")
            tombstone_slug = str(tombstone.get("slug") or "")
            k_slug = str(payload.get("k_slug") or tombstone_slug) or ""
            if tombstone_slug and k_slug != tombstone_slug:
                raise InvalidInput("recover_uid 恢复不得更换 k_slug")
            if not k_slug:
                raise InvalidInput("recover_uid 需要 k_slug（墓碑未记录 slug）")
            if (
                _KNOWLEDGE_UID_RE.fullmatch(str(recover_uid)) is None
                or _TOPIC_ID_RE.fullmatch(k_slug) is None
            ):
                raise InvalidInput("recover_uid/k_slug 非法")
            if conn.execute(
                "SELECT 1 FROM knowledge_docs WHERE k_uid=? OR k_slug=?",
                (str(recover_uid), k_slug),
            ).fetchone() is not None:
                raise InvalidInput(f"知识已存活，不能以 recover_uid 复活: {k_slug}")
            rev_seq = int(tombstone.get("max_rev_seq", 0) or 0) + 1
            last_rev_oid = str(tombstone.get("last_rev_oid", "") or "")
            payload = dict(payload)
            payload.setdefault("k_uid", str(recover_uid))
            payload.setdefault("k_slug", k_slug)
            absorb_value = tombstone.get("absorbed_uids")
            absorb_default = (
                [str(uid) for uid in absorb_value]
                if isinstance(absorb_value, list) else []
            )
            doc = _build_knowledge_doc(
                payload, None, rev_seq=rev_seq,
                parent_oids=[last_rev_oid] if last_rev_oid else [],
                ancestor_oids=[last_rev_oid] if last_rev_oid else [],
                absorb_default=absorb_default,
                actor=actor, model=model,
            )
            remove_tombstone_uid = str(recover_uid)
            corrupt_paths = [
                path
                for path in store.knowledge_dir.glob(
                    f"{k_slug}-{str(recover_uid)[:8]}*.md.corrupt"
                )
            ]
        else:
            # 无墓碑的真实 `.corrupt` 隔离稿恢复（M3 步骤② 自校验失败的产物）。
            if payload.get("k_uid") not in (None, "", str(recover_uid)):
                raise InvalidInput("recover_uid 与载荷 k_uid 不一致")
            if payload.get("base_rev_oid") not in (None, ""):
                raise InvalidInput("recover_uid 与 base_rev_oid 不能同时提供")
            slug_hint = str(payload.get("k_slug") or "")
            pattern = (
                f"{slug_hint}-{str(recover_uid)[:8]}*.md.corrupt"
                if slug_hint else f"*-{str(recover_uid)[:8]}*.md.corrupt"
            )
            candidates = sorted(store.knowledge_dir.glob(pattern))
            if not candidates:
                raise InvalidInput(
                    f"recover_uid 无墓碑且未找到 .corrupt 隔离稿: {recover_uid}"
                )
            for candidate in candidates:
                try:
                    text = candidate.read_text(
                        encoding="utf-8", errors="surrogateescape"
                    )
                    corrupt_doc = parse_knowledge_md(text)
                except (OSError, UnicodeDecodeError, ValueError, TypeError):
                    continue
                if str(corrupt_doc.k_uid) != str(recover_uid):
                    continue
                if slug_hint and str(corrupt_doc.k_slug) != slug_hint:
                    continue
                if not corrupt_doc.sections:
                    continue
                _validate_corrupt_lineage(corrupt_doc, candidate)
                recover_corrupt_path = candidate
                recover_corrupt_text = text
                old_doc = corrupt_doc
                k_slug = str(corrupt_doc.k_slug)
                if conn.execute(
                    "SELECT 1 FROM knowledge_docs WHERE k_uid=? OR k_slug=?",
                    (str(recover_uid), k_slug),
                ).fetchone() is not None:
                    raise InvalidInput(
                        f"知识已存活，不能以 recover_uid 复活: {k_slug}"
                    )
                parent_oids = list(corrupt_doc.parent_oids) or (
                    [str(corrupt_doc.head_rev_oid)]
                    if str(corrupt_doc.head_rev_oid) else []
                )
                ancestor_oids = list(corrupt_doc.ancestor_oids) or list(
                    parent_oids
                )
                payload = dict(payload)
                payload.setdefault("k_uid", str(recover_uid))
                payload.setdefault("k_slug", k_slug)
                doc = _build_knowledge_doc(
                    payload, corrupt_doc,
                    rev_seq=int(corrupt_doc.rev_seq),
                    parent_oids=parent_oids, ancestor_oids=ancestor_oids,
                    actor=actor, model=model,
                )
                break
            if recover_corrupt_path is None:
                raise InvalidInput(
                    "recover_uid 无墓碑且 .corrupt 隔离稿不可解析/身份不匹配: "
                    f"{recover_uid}"
                )
    else:
        base_rev_oid = payload.get("base_rev_oid")
        base_sha = str(payload.get("base_sha") or "")
        if base_rev_oid in (None, ""):
            k_slug = str(payload.get("k_slug", ""))
            k_uid = str(payload.get("k_uid", ""))
            if not k_slug:
                raise InvalidInput("新建知识必须提供 k_slug")
            if not k_uid:
                k_uid = uuid.uuid4().hex
                payload = dict(payload)
                payload["k_uid"] = k_uid
            if _KNOWLEDGE_UID_RE.fullmatch(k_uid) is None:
                raise InvalidInput("k_uid 必须是 32-hex")
            if conn.execute(
                "SELECT 1 FROM knowledge_docs WHERE k_uid=? OR k_slug=?",
                (k_uid, k_slug),
            ).fetchone() is not None:
                raise InvalidInput(f"知识 k_slug/k_uid 已存在: {k_slug}")
            doc = _build_knowledge_doc(
                payload, None, rev_seq=1, parent_oids=[], ancestor_oids=[],
                actor=actor, model=model,
            )
        else:
            row = conn.execute(
                "SELECT * FROM knowledge_docs WHERE head_rev_oid=?",
                (str(base_rev_oid),),
            ).fetchone()
            if row is None:
                k_uid = str(payload.get("k_uid", ""))
                if k_uid:
                    row = conn.execute(
                        "SELECT * FROM knowledge_docs WHERE k_uid=?", (k_uid,)
                    ).fetchone()
                if row is None:
                    raise StaleBase(
                        _knowledge_stale_payload(
                            payload.get("k_slug", ""), None, str(base_rev_oid),
                            base_sha,
                        )
                    )
            cas_ok = (
                str(row["head_rev_oid"]) == str(base_rev_oid)
                and _cas_prefix(base_sha, str(row["md_sha256"]))
            )
            if not cas_ok and not force_merge:
                raise StaleBase(
                    _knowledge_stale_payload(
                        row["k_slug"], row, str(base_rev_oid), base_sha
                    )
                )
            k_slug = str(payload.get("k_slug") or row["k_slug"])
            k_uid = str(payload.get("k_uid") or row["k_uid"])
            if k_slug != str(row["k_slug"]) or k_uid != str(row["k_uid"]):
                raise InvalidInput("修订不得改变 k_slug/k_uid 身份")
            old_doc = _load_knowledge_md(store, row)
            old_row = row
            old_md_text = (store.knowledge_dir / f"{k_slug}.md").read_text(
                encoding="utf-8"
            )
            if amend_effective:
                published_oids, ledger_corrupt = read_published_oids(store)
                if ledger_corrupt or str(old_doc.head_rev_oid) in published_oids:
                    # 封板（或台账损坏失败关闭）：原地 amend 会篡改跨端已封板修订，
                    # 自动降级为普通下一修订，绝不覆盖已封板 head。
                    amend_effective = False
                    degraded = True
            if amend_effective:
                # C4 跨 actor 降级：既有 last_actor 与本次 actor 主体不一 → 视同切换
                # 角色，自动降级为普通下一修订（rev_seq+1），零持久化格式变更。
                old_actor = str(getattr(old_doc, "last_actor", "") or "")
                if (
                    old_actor
                    and actor
                    and _actor_subject(old_actor) != _actor_subject(actor)
                ):
                    amend_effective = False
                    degraded = True
            if amend_effective:
                rev_seq = int(old_doc.rev_seq)
                parent_oids = list(old_doc.parent_oids)
                ancestor_oids = list(old_doc.ancestor_oids)
            else:
                rev_seq = int(old_doc.rev_seq) + 1
                parent_oids = [str(old_doc.head_rev_oid)]
                ancestor_oids = (
                    [str(oid) for oid in old_doc.ancestor_oids]
                    + [str(old_doc.head_rev_oid)]
                )[-16:]
            doc = _build_knowledge_doc(
                payload, old_doc, rev_seq=rev_seq,
                parent_oids=parent_oids, ancestor_oids=ancestor_oids,
                actor=actor, model=model,
            )
            md_path = store.knowledge_dir / f"{k_slug}.md"

    doc.k_uid = str(payload.get("k_uid") or doc.k_uid)
    doc.k_slug = str(payload.get("k_slug") or doc.k_slug)
    normalized, md_text, krev_text, new_oid = _finalize_knowledge_doc(
        doc, old_doc, rev_seq=int(doc.rev_seq)
    )
    slug = str(normalized.k_slug)
    md_path = md_path or (store.knowledge_dir / f"{slug}.md")
    krev_path = store.k_revs_dir / krev_file_name(new_oid)
    # rev_seq 代数规则（首建 1 / 修订 parent+1 / amend 不变 / recover max+1 /
    # `.corrupt` 隔离稿恢复沿用隔离稿内最后合法修订的 rev_seq）
    if recover_corrupt_path is not None:
        if int(normalized.rev_seq) != int(old_doc.rev_seq):
            raise InvalidInput("knowledge .corrupt 恢复的 rev_seq 代数校验失败")
    elif old_doc is None:
        if remove_tombstone_uid is None and int(normalized.rev_seq) != 1:
            raise InvalidInput("新建知识 rev_seq 必须为 1")
        if remove_tombstone_uid is not None and int(normalized.rev_seq) < 2:
            raise InvalidInput("recover_uid 的 rev_seq 必须大于墓碑 max_rev_seq")
    else:
        expected = int(old_doc.rev_seq) if amend_effective else int(old_doc.rev_seq) + 1
        if int(normalized.rev_seq) != expected:
            raise InvalidInput("knowledge rev_seq 代数校验失败")
    return {
        "k_uid": str(normalized.k_uid),
        "k_slug": slug,
        "old_doc": old_doc,
        "old_row": old_row,
        "old_md_text": old_md_text,
        "old_md_path": str(md_path) if old_md_text is not None else None,
        "md_path": md_path,
        "krev_path": krev_path,
        "new_doc": normalized,
        "md_text": md_text,
        "md_sha": sha256_text(md_text),
        "krev_text": krev_text,
        "krev_sha": sha256_text(krev_text),
        "new_rev_oid": new_oid,
        "old_rev_oid": (
            str(old_doc.head_rev_oid) if old_doc is not None else ""
        ),
        "rev_seq": int(normalized.rev_seq),
        "amend": amend_effective,
        "degraded": degraded,
        "candidate_relations": [dict(relation) for relation in doc.relations],
        "remove_tombstone_uid": remove_tombstone_uid,
        "corrupt_paths": corrupt_paths,
        "recover_corrupt_path": recover_corrupt_path,
        "recover_corrupt_text": recover_corrupt_text,
        "created": old_doc is None,
    }


def _prepare_knowledge_plan(store, conn, entries, *, amend_default: bool,
                            force_merge: bool, actor: str, model: str) -> list:
    """多条 knowledge mutation 计划；同批 k_uid/k_slug 不得重复。"""
    if entries is None:
        return []
    if not isinstance(entries, list):
        raise InvalidInput("knowledge_mutations 必须是数组")
    plan: list = []
    seen_uid: set = set()
    seen_slug: set = set()
    for entry in entries:
        item = _prepare_knowledge_entry(
            store, conn, entry, amend_default=amend_default,
            force_merge=force_merge, actor=actor, model=model,
        )
        if item["k_uid"] in seen_uid or item["k_slug"] in seen_slug:
            raise InvalidInput(f"同批知识变更重复: {item['k_slug']}")
        seen_uid.add(item["k_uid"])
        seen_slug.add(item["k_slug"])
        plan.append(item)
    _validate_knowledge_relation_hygiene(conn, plan)
    return plan


def _relation_pair(relation) -> tuple:
    return (str(relation.get("type", "")), str(relation.get("target_uid", "")))


def _plan_relations(item) -> list:
    """计划项的有效关系：归一化前的**候选**集合（pass 2 与批内 overlay 唯一口径）。"""
    relations = item.get("candidate_relations")
    return relations if isinstance(relations, list) else []


def _extends_targets_of(relations) -> set:
    """关系列表中的外出 `extends` 目标集（单一出处，三处调用共用）。"""
    return {
        str(relation.get("target_uid", ""))
        for relation in relations
        if str(relation.get("type", "")) == "extends"
    }


def _knowledge_extends_targets(conn, batch, k_uid: str) -> set:
    """某 k_uid 的有效外出 `extends` 目标集：批内计划优先，其次 DB 现存边。"""
    item = batch.get(str(k_uid))
    if item is not None:
        return _extends_targets_of(_plan_relations(item))
    return {
        str(row["dst_k_uid"])
        for row in conn.execute(
            "SELECT dst_k_uid FROM knowledge_edges"
            " WHERE src_k_uid=? AND rel_type='extends'",
            (str(k_uid),),
        ).fetchall()
    }


def _resolve_relation_target(conn, batch, target_uid: str):
    """本地解析关系目标：批内文档 / 存活 DB 文档 / 吸收闭包存活目标；否则 None。"""
    uid = str(target_uid)
    if uid in batch:
        return uid
    if conn.execute(
        "SELECT 1 FROM knowledge_docs WHERE k_uid=?", (uid,)
    ).fetchone() is not None:
        return uid
    return _knowledge_absorbed_target(conn, uid)


def _knowledge_has_incoming_extends(conn, batch, k_uid: str) -> bool:
    """被存文档是否已有入向 `extends` 伴生（DB 经吸收闭包穿透 + 批内计划）。"""
    uid = str(k_uid)
    targets = knowledge_target_uids(conn, uid)
    marks = ",".join("?" * len(targets))
    row = conn.execute(
        f"SELECT 1 FROM knowledge_edges WHERE rel_type='extends'"
        f" AND dst_k_uid IN ({marks}) AND src_k_uid != ? LIMIT 1",
        [*targets, uid],
    ).fetchone()
    if row is not None:
        return True
    target_set = set(targets)
    for other_uid, other in batch.items():
        if other_uid == uid:
            continue
        for relation_target in _extends_targets_of(_plan_relations(other)):
            resolved = _resolve_relation_target(conn, batch, relation_target)
            if resolved is not None and resolved in target_set:
                return True
    return False


def _validate_added_extends(conn, batch, item, target_uid: str) -> None:
    """新增 `extends` 的 (3)-(6) 查：单伴生、可解析、目标无外出、自身无入向。"""
    outgoing = _extends_targets_of(_plan_relations(item))
    if len(outgoing) > 1:
        raise InvalidInput(
            f"知识文档最多 1 条外出 extends: {item['k_slug']}"
        )
    resolved = _resolve_relation_target(conn, batch, target_uid)
    if resolved is None:
        raise InvalidInput(f"知识 extends 目标不可本地解析: {target_uid}")
    if _knowledge_extends_targets(conn, batch, resolved):
        raise InvalidInput(
            f"知识 extends 目标自身已持有外出 extends（禁止 2 跳链）: {target_uid}"
        )
    if _knowledge_has_incoming_extends(conn, batch, item["k_uid"]):
        raise InvalidInput(
            f"知识文档已有入向 extends 伴生，不能再新增外出 extends: "
            f"{item['k_slug']}"
        )


def _validate_knowledge_relation_hygiene(conn, plan) -> None:
    """C1 pass 2：只校验**新增** `(type, target_uid)` 关系对（diff-only）。

    存量/孤儿文档里已存在的键（含非白名单类型、孤儿目标）与仅改 note 的编辑
    原样通过，绝不砖化老文档；新增的 `extends` 另过单伴生/可解析/无 2 跳链四查。
    """
    batch = {str(item["k_uid"]): item for item in plan}
    for item in plan:
        old_doc = item["old_doc"]
        existing = (
            {_relation_pair(relation) for relation in old_doc.relations}
            if old_doc is not None else set()
        )
        added: list = []
        for relation in _plan_relations(item):
            pair = _relation_pair(relation)
            if pair in existing or pair in added:
                continue
            added.append(pair)
        for rel_type, target_uid in added:
            if rel_type not in _K_RELATION_TYPES:
                raise InvalidInput(
                    f"知识关系类型非法（只允许 "
                    f"{'/'.join(sorted(_K_RELATION_TYPES))}）: {rel_type!r}"
                )
            if target_uid == str(item["k_uid"]):
                raise InvalidInput(f"知识关系不得自指: {item['k_slug']}")
            if rel_type == "extends":
                _validate_added_extends(conn, batch, item, target_uid)


def _write_knowledge_plan(store, conn, plan) -> dict:
    """有序原子写 krev → knowledge md → 墓碑清理；DB upsert 由调用方事务提交。"""
    fragment = {
        "pre_files": {},
        "post_hashes": {},
        "created": [],
        "k_entries": [],
        "new_krev_oid": "",
        "new_krev_oids": [],
        "tombstone_oids": [],
        "deferred": [],
        "knowledge": [],
        "wm_extensions": [],
    }
    if not plan:
        return fragment
    store.ensure_gitignore()
    recover_uids = []
    for item in plan:
        item["md_path"].parent.mkdir(parents=True, exist_ok=True)
        item["krev_path"].parent.mkdir(parents=True, exist_ok=True)
        if item["old_md_text"] is not None:
            fragment["pre_files"][str(item["md_path"])] = item["old_md_text"]
        else:
            fragment["created"].append(str(item["md_path"]))
        if item.get("recover_corrupt_path") is not None:
            # 隔离稿原文进 undo 快照；提交成功后才物理删除，undo 可原样恢复。
            fragment["pre_files"][str(item["recover_corrupt_path"])] = (
                item["recover_corrupt_text"]
            )
            fragment["deferred"].append(item["recover_corrupt_path"])
        if not item["krev_path"].is_file():
            fragment["created"].append(str(item["krev_path"]))
        atomic_write_text(item["krev_path"], item["krev_text"])
        atomic_write_text(item["md_path"], item["md_text"])
        stat = item["md_path"].stat()
        upsert_knowledge_doc(
            conn, item["new_doc"], item["md_sha"], stat.st_mtime_ns, stat.st_size
        )
        fragment["post_hashes"][str(item["md_path"])] = item["md_sha"]
        fragment["post_hashes"][str(item["krev_path"])] = item["krev_sha"]
        fragment["k_entries"].append(
            {
                "k_slug": item["k_slug"],
                "k_uid": item["k_uid"],
                "old_rev_oid": item["old_rev_oid"],
                "new_rev_oid": item["new_rev_oid"],
                "expected_md_sha": item["md_sha"],
            }
        )
        fragment["new_krev_oids"].append(item["new_rev_oid"])
        fragment["knowledge"].append(
            {
                "k_uid": item["k_uid"],
                "k_slug": item["k_slug"],
                "rev_oid": item["new_rev_oid"],
                "rev_seq": item["rev_seq"],
            }
        )
        if item["remove_tombstone_uid"]:
            recover_uids.append(item["remove_tombstone_uid"])
        fragment["deferred"].extend(item["corrupt_paths"])
    if fragment["new_krev_oids"]:
        fragment["new_krev_oid"] = fragment["new_krev_oids"][0]
    if recover_uids:
        ledger, is_corrupt = read_tombstones_ledger(store)
        if is_corrupt:
            raise InvalidInput(
                "墓碑台账损坏（失败关闭）：请修复或删除 tombstones/index.json"
            )
        if store.tombstones_path.is_file():
            fragment["pre_files"][str(store.tombstones_path)] = (
                store.tombstones_path.read_text(encoding="utf-8")
            )
        else:
            fragment["created"].append(str(store.tombstones_path))
        for uid in recover_uids:
            ledger.pop(str(uid), None)
            conn.execute("DELETE FROM knowledge_tombstones WHERE uid=?", (str(uid),))
        store.tombstones_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            store.tombstones_path,
            json.dumps(
                {"v": 1, "tombstones": ledger},
                ensure_ascii=False, sort_keys=True, indent=2,
            ) + "\n",
        )
        fragment["post_hashes"][str(store.tombstones_path)] = sha256_text(
            store.tombstones_path.read_text(encoding="utf-8")
        )
    fragment["wm_extensions"] = _new_extends_edges_from_plan(plan)
    return fragment


def _merge_knowledge_undo(undo_payload: dict, fragment: dict) -> None:
    if not fragment or not fragment.get("k_entries"):
        return
    undo_payload.setdefault("pre_files", {}).update(fragment["pre_files"])
    undo_payload.setdefault("post_hashes", {}).update(fragment["post_hashes"])
    undo_payload.setdefault("created", []).extend(fragment["created"])
    undo_payload["k_entries"] = fragment["k_entries"]
    undo_payload["new_krev_oid"] = fragment["new_krev_oid"]
    undo_payload["new_krev_oids"] = fragment["new_krev_oids"]
    if fragment["tombstone_oids"]:
        undo_payload["tombstone_oids"] = fragment["tombstone_oids"]


def _knowledge_head_oid(conn, k_uid: str):
    row = conn.execute(
        "SELECT head_rev_oid FROM knowledge_docs WHERE k_uid=?", (str(k_uid),)
    ).fetchone()
    return str(row["head_rev_oid"]) if row is not None else None


def _knowledge_is_deleted(conn, k_uid: str) -> bool:
    row = conn.execute(
        "SELECT merged_into_uid FROM knowledge_tombstones WHERE uid=?",
        (str(k_uid),),
    ).fetchone()
    return row is not None and not str(row["merged_into_uid"] or "")


def _normalize_ref_list(value, label: str) -> list:
    if value is None:
        return []
    if not isinstance(value, list):
        raise InvalidInput(f"{label} 必须是数组")
    refs = []
    for index, ref in enumerate(value):
        if not isinstance(ref, dict):
            raise InvalidInput(f"{label}[{index}] 必须是对象")
        unknown = sorted(set(ref) - {"k_uid", "k_slug", "rev_oid", "note"})
        if unknown:
            raise InvalidInput(f"{label}[{index}] 未知字段: {', '.join(unknown)}")
        k_uid = str(ref.get("k_uid", ""))
        k_slug = str(ref.get("k_slug", ""))
        if _KNOWLEDGE_UID_RE.fullmatch(k_uid) is None:
            raise InvalidInput(f"{label}[{index}] k_uid 必须是 32-hex")
        if _TOPIC_ID_RE.fullmatch(k_slug) is None:
            raise InvalidInput(f"{label}[{index}] k_slug 非法")
        rev_oid = ref.get("rev_oid")
        if rev_oid is not None and not isinstance(rev_oid, str):
            raise InvalidInput(f"{label}[{index}] rev_oid 必须是字符串")
        refs.append(
            {
                "k_uid": k_uid,
                "k_slug": k_slug,
                "rev_oid": str(rev_oid or ""),
                "note": str(ref.get("note", "") or ""),
            }
        )
    return refs


def _knowledge_refs_from_db(conn, topic_id: str) -> list:
    """head 分片缺失时的绑定继承快照（DB 派生行是冷重建可恢复的持久化基态）。"""
    rows = conn.execute(
        "SELECT k_uid, k_slug, bound_rev_oid, note FROM topic_knowledge_refs"
        " WHERE topic_id=? ORDER BY rowid",
        (str(topic_id),),
    ).fetchall()
    return [
        {
            "k_uid": str(row["k_uid"]),
            "k_slug": str(row["k_slug"]),
            "rev_oid": str(row["bound_rev_oid"]),
            "note": str(row["note"]),
        }
        for row in rows
    ]


def _resolve_knowledge_refs(conn, base_header: dict, payload: dict, plan) -> list:
    """绑定继承 / 同轮刷新 / suspect 显式确认 / deleted 自动摘除。"""
    base_refs = _normalize_ref_list(
        (base_header or {}).get("knowledge_refs"), "knowledge_refs"
    )
    explicit = None
    if "knowledge_refs" in payload and payload.get("knowledge_refs") is not None:
        explicit = _normalize_ref_list(payload.get("knowledge_refs"), "knowledge_refs")
    refresh_value = payload.get("refresh_knowledge_refs")
    if refresh_value is not None and not isinstance(refresh_value, bool):
        raise InvalidInput("refresh_knowledge_refs 必须是布尔值")
    refresh = bool(refresh_value) or explicit is not None
    ordered: dict = {}
    for ref in explicit if explicit is not None else base_refs:
        head = _knowledge_head_oid(conn, ref["k_uid"])
        if refresh and head is not None:
            ref["rev_oid"] = head
        elif not ref["rev_oid"]:
            if head is None:
                continue
            ref["rev_oid"] = head
        ordered[ref["k_uid"]] = ref
    plan_uids = {item["k_uid"] for item in plan}
    for item in plan:
        existing = ordered.get(item["k_uid"])
        note = existing["note"] if existing is not None else ""
        ordered[item["k_uid"]] = {
            "k_uid": item["k_uid"],
            "k_slug": item["k_slug"],
            "rev_oid": item["new_rev_oid"],
            "note": note,
        }
    result = []
    for ref in ordered.values():
        if _knowledge_is_deleted(conn, ref["k_uid"]) and ref["k_uid"] not in plan_uids:
            continue
        result.append(ref)
    return result


def _set_knowledge_refs_header(header: dict, refs: list) -> None:
    if refs:
        header["knowledge_refs"] = refs
    else:
        header.pop("knowledge_refs", None)


def _merge_knowledge_ref_lists(*snapshots) -> list:
    ordered: dict = {}
    for snapshot in snapshots:
        for ref in snapshot or []:
            if not isinstance(ref, dict):
                continue
            k_uid = str(ref.get("k_uid", ""))
            if not k_uid or k_uid in ordered:
                continue
            ordered[k_uid] = {
                "k_uid": k_uid,
                "k_slug": str(ref.get("k_slug", "")),
                "rev_oid": str(ref.get("rev_oid", "")),
                "note": str(ref.get("note", "") or ""),
            }
    return list(ordered.values())


def _similar_knowledge_hint(conn, payload: dict) -> list:
    """新建知识查重提示：标题/摘要/别名覆盖率 ≥35%（fail-open）。"""
    try:
        text = " ".join(
            [
                str(payload.get("title", "")),
                str(payload.get("summary", "")),
                *[str(alias) for alias in (payload.get("aliases") or [])],
            ]
        )
        tokens = tokenize(text)
        if not tokens:
            return []
        denominator = len(tokens)
        scored = []
        for row in conn.execute(
            "SELECT k_uid, k_slug, title, aliases_json, summary FROM knowledge_docs"
        ):
            if str(row["k_uid"]) == str(payload.get("k_uid", "")) or str(
                row["k_slug"]
            ) == str(payload.get("k_slug", "")):
                continue
            try:
                aliases = json.loads(row["aliases_json"])
            except (TypeError, ValueError):
                aliases = []
            candidate = " ".join(
                [str(row["title"]), str(row["summary"])]
                + [str(alias) for alias in aliases if isinstance(alias, str)]
            )
            matched = len(tokens & tokenize(candidate))
            score = round(100 * matched / denominator)
            if score >= 35:
                scored.append(
                    {
                        "k_uid": str(row["k_uid"]),
                        "k_slug": str(row["k_slug"]),
                        "title": str(row["title"]),
                        "score": score,
                    }
                )
        scored.sort(key=lambda entry: (-entry["score"], entry["k_slug"]))
        return scored[:3]
    except Exception:
        return []


# ---------- save 载荷白名单（P5：校验钉在 _save_locked 入口，先于分支树） ----------

_SAVE_TOP_KEYS = frozenset({
    "topic_id", "title", "base_hop", "base_sha", "session_id", "actor",
    "model", "summary", "next_focus", "parent_hops", "mutations", "artifacts",
    "knowledge_refs", "refresh_knowledge_refs", "knowledge_mutations",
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
    if payload.get("refresh_knowledge_refs") is not None and not isinstance(
        payload.get("refresh_knowledge_refs"), bool
    ):
        raise InvalidInput("refresh_knowledge_refs 必须是布尔值")
    if payload.get("knowledge_refs") is not None:
        _normalize_ref_list(payload.get("knowledge_refs"), "knowledge_refs")
    knowledge_mutations = payload.get("knowledge_mutations")
    if knowledge_mutations is not None:
        if not isinstance(knowledge_mutations, list):
            raise InvalidInput("knowledge_mutations 必须是数组")
        for entry in knowledge_mutations:
            _validate_knowledge_payload(entry)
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
        result = _save_new_topic(
            store, conn, payload, topic_id, actor, model,
            knowledge_entries=payload.get("knowledge_mutations"),
        )
        if similar is not None:
            result["similar_topics"] = similar
        if payload.get("knowledge_mutations"):
            hints = []
            for entry in payload.get("knowledge_mutations") or []:
                if entry.get("base_rev_oid") in (None, "") and not entry.get(
                    "recover_uid"
                ):
                    hints.extend(_similar_knowledge_hint(conn, entry))
            if hints:
                result["similar_knowledge"] = hints[:3]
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
            actor, model, knowledge_entries=payload.get("knowledge_mutations"),
        )

    if base_hop != head:
        if force_merge:
            return _save_force_merge(
                store, conn, payload, topic_id, row, chain, rep, base_hop, mutations,
                actor, model, knowledge_entries=payload.get("knowledge_mutations"),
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
                actor, model, knowledge_entries=payload.get("knowledge_mutations"),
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
                force_merge=force_merge,
            )
        # 封板/session 失配/head 缺失 → 自动降级新建下一跳（场景 2B）
        degraded_from = head
    else:
        # head 分片缺失同样走降级新建（D-P20 复审 #9）
        degraded_from = head if head_missing else None

    _counters, allocate = _make_allocator(conn, topic_id, rep.doc)
    blocks = _normalize_mutations(conn, topic_id, rep.doc, rep, mutations, allocate)
    knowledge_plan = _prepare_knowledge_plan(
        store, conn, payload.get("knowledge_mutations"), amend_default=False,
        force_merge=force_merge, actor=actor, model=model,
    )
    base_header = (
        chain[-1].hop.header if chain
        else {"knowledge_refs": _knowledge_refs_from_db(conn, topic_id)}
    )
    knowledge_refs = _resolve_knowledge_refs(
        conn, base_header, payload, knowledge_plan
    )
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
    _set_knowledge_refs_header(header, knowledge_refs)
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
        degraded_from=degraded_from, knowledge_plan=knowledge_plan,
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
    if committed["knowledge"]:
        result["knowledge"] = committed["knowledge"]
    if committed["wm_extensions"]:
        result["_wm_extensions"] = list(committed["wm_extensions"])
    if committed["deferred"]:
        result["_deferred"] = list(committed["deferred"])
    return result


def _save_force_merge(store, conn, payload, topic_id, row, chain, rep, base_hop,
                      mutations, actor, model, knowledge_entries=None):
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
    knowledge_plan = _prepare_knowledge_plan(
        store, conn, knowledge_entries, amend_default=False, force_merge=True,
        actor=actor, model=model,
    )
    head_loaded = _load_hop(store, row["head_hop"])
    if head_loaded is not None:
        head_header = head_loaded.hop.header
    elif chain:
        head_header = chain[-1].hop.header
    else:
        head_header = {
            "knowledge_refs": _knowledge_refs_from_db(conn, topic_id)
        }
    knowledge_refs = _resolve_knowledge_refs(
        conn, head_header, payload, knowledge_plan
    )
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
    _set_knowledge_refs_header(header, knowledge_refs)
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
        knowledge_plan=knowledge_plan,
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
    if committed["knowledge"]:
        result["knowledge"] = committed["knowledge"]
    if committed["wm_extensions"]:
        result["_wm_extensions"] = list(committed["wm_extensions"])
    if committed["deferred"]:
        result["_deferred"] = list(committed["deferred"])
    return result


def cmd_save(args) -> tuple[dict, int]:
    """`td save --stdin | --json-file [--amend] [--fork-as] [--force-merge]`。"""
    payload = _read_save_payload(args)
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
    written_extensions: list = []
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
            written_extensions = result.pop("_wm_extensions", [])
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        # pending 记录的删除须在锁内：防止与并发命令的 pending 记录互删
        for path in deferred:
            path.unlink(missing_ok=True)
        try:
            record_spec = _record_spec_from_save(
                conn, payload, result, written_extensions=written_extensions
            )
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


# ---------- td k save（design §3.4.2 / C2） ----------


def _k_save_locked(store, conn, payload, amend, force_merge):
    """独立知识写路径：双因子 CAS + 章节增量 + 单调 rev_seq + 共享 undo。"""
    _validate_knowledge_payload(payload)
    actor = _normalize_actor(payload.get("actor"))
    model = _normalize_model(payload.get("model"))
    plan = _prepare_knowledge_plan(
        store, conn, [payload], amend_default=bool(amend),
        force_merge=bool(force_merge), actor=actor, model=model,
    )
    item = plan[0]
    amend_effective = bool(item["amend"])
    degraded = bool(item["degraded"])
    deferred: list = []
    pending_path = store.root / _AMEND_PENDING_NAME
    if amend_effective:
        atomic_write_text(
            pending_path,
            json.dumps(
                {
                    "hop_id": "",
                    "expected_sha": "",
                    "k_entries": [
                        {
                            "k_slug": item["k_slug"],
                            "k_uid": item["k_uid"],
                            "old_rev_oid": item["old_rev_oid"],
                            "new_rev_oid": item["new_rev_oid"],
                            "expected_md_sha": item["md_sha"],
                        }
                    ],
                }
            ),
        )
        deferred.append(pending_path)
    fragment = _write_knowledge_plan(store, conn, plan)
    deferred.extend(fragment["deferred"])
    undo_payload = {
        "pre_files": fragment["pre_files"],
        "post_hashes": fragment["post_hashes"],
        "created": fragment["created"],
        "new_hop": "",
        "amend": amend_effective,
        "k_entries": fragment["k_entries"],
        "new_krev_oid": fragment["new_krev_oid"],
        "new_krev_oids": fragment["new_krev_oids"],
    }
    if fragment["tombstone_oids"]:
        undo_payload["tombstone_oids"] = fragment["tombstone_oids"]
    push_undo(
        conn,
        "k_amend" if amend_effective else "k_save",
        f"知识 {item['k_slug']} rev_seq {item['rev_seq']}",
        undo_payload,
    )
    result = {
        "status": "OK",
        "k_uid": item["k_uid"],
        "k_slug": item["k_slug"],
        "rev_seq": item["rev_seq"],
        "head_rev_oid": item["new_rev_oid"],
        "base_sha": item["md_sha"],
        "amend": amend_effective,
        "echo": (
            f"⚓ TopicDock-K: {item['k_slug']} "
            f"({item['new_rev_oid'][3:9]}@{item['md_sha'][:6]})"
        ),
    }
    if item["old_rev_oid"] == "":
        hint = _similar_knowledge_hint(conn, payload)
        if hint:
            result["similar_knowledge"] = hint
    if degraded:
        result["degraded"] = True
    result["_wm_extensions"] = _new_extends_edges_from_plan(plan)
    if deferred:
        result["_deferred"] = deferred
    return result


def cmd_k_save(args) -> tuple[dict, int]:
    """`td k save --stdin | --json-file [--amend] [--force-merge]`。"""
    payload = _read_save_payload(args)
    store, early = _read_command_common(args)
    if early is not None:
        return early
    with store.exclusive_lock():
        conn, _heal = ensure_store_healthy(store)
        assert_no_stuck_tombstone_pending(store)
        record_spec: dict = {}
        written_extensions: list = []
        try:
            result = _k_save_locked(
                store, conn, payload,
                bool(getattr(args, "amend", False)),
                bool(getattr(args, "force_merge", False)),
            )
            deferred = result.pop("_deferred", [])
            written_extensions = result.pop("_wm_extensions", [])
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        for path in deferred:
            path.unlink(missing_ok=True)
        try:
            record_spec = _record_spec_from_k_save(
                conn, payload, result, written_extensions=written_extensions
            )
        except BaseException:
            record_spec = {}
    if record_spec:
        _record_session_watermark(store, **record_spec)
    return result, EXIT_OK


# ---------- M5 读路径：知识命令集（td k list/use/view/match）与渐进披露 ----------

_KNOWLEDGE_COLUMNS = (
    "k_uid, k_slug, rev_seq, title, domain, aliases_json, summary, valid_for,"
    " outline_json, head_rev_oid, updated_at, md_sha256"
)
_KNOWLEDGE_LIST_SQL = (
    f"SELECT {_KNOWLEDGE_COLUMNS} FROM knowledge_docs"
    " ORDER BY updated_at DESC, k_slug ASC"
)
_KNOWLEDGE_SELECTOR_RE = re.compile(r"^(\d+)(?:\.(\d+))?$")


def _knowledge_json_list(text) -> list:
    try:
        value = json.loads(str(text or "[]"))
    except ValueError:
        return []
    return value if isinstance(value, list) else []


def _knowledge_aliases(row) -> list:
    return [str(item) for item in _knowledge_json_list(row["aliases_json"])]


def _knowledge_outline(row) -> list:
    return [
        entry for entry in _knowledge_json_list(row["outline_json"])
        if isinstance(entry, dict)
    ]


def _knowledge_indexed_rows(conn) -> list:
    """全库稳定序号：`(1-based 全局连续编号, row)`（updated_at DESC, k_slug ASC）。"""
    rows = conn.execute(_KNOWLEDGE_LIST_SQL).fetchall()
    return list(enumerate(rows, 1))


def _knowledge_list_rows(conn, domain=None, filter_kw=None) -> list:
    """过滤后的 `(全局编号, row)`：编号在全库上计算，过滤不重排编号空间。"""
    indexed = _knowledge_indexed_rows(conn)
    if domain:
        wanted = str(domain)
        indexed = [
            (index, row) for index, row in indexed
            if str(row["domain"]) == wanted
        ]
    if filter_kw:
        keyword = str(filter_kw).lower()

        def _hit(row) -> bool:
            for name in ("k_slug", "title", "domain", "summary"):
                if keyword in str(row[name]).lower():
                    return True
            return keyword in " ".join(_knowledge_aliases(row)).lower()

        indexed = [
            (index, row) for index, row in indexed if _hit(row)
        ]
    return indexed


def _knowledge_domain_counts(conn) -> dict:
    return {
        str(row["domain"]): int(row["count"])
        for row in conn.execute(
            "SELECT domain, COUNT(*) AS count FROM knowledge_docs"
            " GROUP BY domain ORDER BY domain"
        )
    }


def _knowledge_row_base(row) -> dict:
    return {
        "k_uid": str(row["k_uid"]),
        "k_slug": str(row["k_slug"]),
        "rev_seq": int(row["rev_seq"]),
        "title": str(row["title"]),
        "domain": str(row["domain"]),
        "aliases": _knowledge_aliases(row),
        "summary": str(row["summary"]),
        "valid_for": str(row["valid_for"]),
        "head_rev_oid": str(row["head_rev_oid"]),
        "base_sha": str(row["md_sha256"]),
        "updated_at": str(row["updated_at"]),
    }


def _resolve_knowledge_selector(conn, selector):
    """`<k_slug|index|index.sec>` → (row, 1-based section ordinal | None)。"""
    text = str(selector or "").strip()
    if not text:
        raise InvalidInput("需要知识 selector（k_slug / 序号 / 序号.节号）")
    matched = _KNOWLEDGE_SELECTOR_RE.fullmatch(text)
    if matched is not None:
        rows = conn.execute(_KNOWLEDGE_LIST_SQL).fetchall()
        index = int(matched.group(1))
        if index < 1 or index > len(rows):
            raise InvalidInput(f"知识序号超出列表范围: {index}")
        ordinal = int(matched.group(2)) if matched.group(2) else None
        return rows[index - 1], ordinal
    slug, ordinal = text, None
    if "." in text:
        prefix, _dot, suffix = text.rpartition(".")
        if suffix.isdigit():
            slug, ordinal = prefix, int(suffix)
    row = conn.execute(
        f"SELECT {_KNOWLEDGE_COLUMNS} FROM knowledge_docs WHERE k_slug=?",
        (slug,),
    ).fetchone()
    if row is None:
        raise ItemNotFoundError(f"知识不存在: {slug}")
    return row, ordinal


def _validate_knowledge_section_ids(row, section_ids) -> None:
    """显式 sec_id 必须命中文档实际章节集；未知项 → InvalidInput(exit 7)。"""
    if not section_ids:
        return
    known = {str(entry.get("sec_id", "")) for entry in _knowledge_outline(row)}
    unknown = [sec_id for sec_id in section_ids if sec_id not in known]
    if unknown:
        raise InvalidInput(
            f"未知章节 sec_id: {', '.join(str(item) for item in unknown)}"
        )


def _knowledge_section_ids(args, row, ordinal) -> list | None:
    outline = _knowledge_outline(row)
    ids: list = []
    raw = getattr(args, "section", None)
    if raw:
        for part in str(raw).split(","):
            part = part.strip()
            if not part:
                continue
            if part.isdigit():
                index = int(part)
                if index < 1 or index > len(outline):
                    raise InvalidInput(f"章节序号超出范围: {index}")
                ids.append(str(outline[index - 1].get("sec_id", "")))
            else:
                ids.append(part.upper() if part.lower().startswith("s") else part)
    if ordinal is not None:
        if ordinal < 1 or ordinal > len(outline):
            raise InvalidInput(f"章节序号超出范围: {ordinal}")
        ids.append(str(outline[ordinal - 1].get("sec_id", "")))
    deduped = list(dict.fromkeys(ids))
    _validate_knowledge_section_ids(row, deduped)
    return deduped or None


def _load_knowledge_doc(store, k_slug: str):
    path = store.knowledge_dir / f"{k_slug}.md"
    if not path.is_file():
        return None
    try:
        return parse_knowledge_md(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _render_knowledge_sections_text(doc, section_ids=None) -> str:
    """按教程章节顺序渲染正文（可裁到指定 sec_id 集合）。"""
    lines: list = []
    for section in doc.sections:
        if section_ids is not None and section.sec_id not in section_ids:
            continue
        lines.append(f"### [{section.sec_id}] {section.title}")
        lines.append(f"- 核心洞察: {section.insight}")
        lines.append("")
        lines.append(str(section.body))
        for index, example in enumerate(section.examples, 1):
            payload = _knowledge_example_payload(example)
            lines.append(f"- 典型例证 {index}: {payload['title']}")
            lines.append(f"  - 场景: {payload['scenario']}")
            lines.append(f"  - 结论: {payload['takeaway']}")
        lines.append("")
    if not lines:
        return ""
    return "\n".join(lines).rstrip("\n") + "\n"


def _knowledge_relations(conn, k_uid: str) -> list:
    rows = conn.execute(
        "SELECT e.rel_type, e.dst_slug, e.dst_k_uid, e.note, d.title AS target_title"
        " FROM knowledge_edges e"
        " LEFT JOIN knowledge_docs d ON d.k_uid=e.dst_k_uid"
        " WHERE e.src_k_uid=? ORDER BY e.rel_type, e.dst_slug",
        (str(k_uid),),
    ).fetchall()
    return [
        {
            "type": str(row["rel_type"]),
            "target_slug": str(row["dst_slug"]),
            "target_uid": str(row["dst_k_uid"]),
            "target_title": str(row["target_title"] or ""),
            "note": str(row["note"]),
        }
        for row in rows
    ]


def _knowledge_active_topics(conn, k_uid: str) -> list:
    rows = conn.execute(
        "SELECT r.topic_id, t.title FROM topic_knowledge_refs r"
        " JOIN topics t ON t.topic_id=r.topic_id"
        " WHERE r.k_uid=? ORDER BY r.topic_id",
        (str(k_uid),),
    ).fetchall()
    return [
        {"topic_id": str(row["topic_id"]), "title": str(row["title"])}
        for row in rows
    ]


def _knowledge_payload_from_doc(conn, row, doc, *, section_ids=None) -> dict:
    """已解析 doc 的挂载载荷（供主文档与伴生文档共用同一文本基座）。"""
    payload = _knowledge_row_base(row)
    payload["status"] = "OK"
    payload["text"] = _render_knowledge_sections_text(doc, section_ids)
    payload["relations"] = _knowledge_relations(conn, payload["k_uid"])
    payload["active_topics"] = _knowledge_active_topics(conn, payload["k_uid"])
    # 整篇连贯渲染的结构化正文（自然阅读序，仅选中章节）；
    # `_` 前缀保证 --json 与嵌套内联都不泄漏（顶层由 _visible_items 过滤，
    # 嵌入前经 _strip_internal_payload 剥离）。
    payload["_sections"] = [
        {
            "sec_id": section.sec_id,
            "title": section.title,
            "insight": section.insight,
            "body": section.body,
            "examples": [
                _knowledge_example_payload(example)
                for example in section.examples
            ],
        }
        for section in doc.sections
        if section_ids is None or section.sec_id in section_ids
    ]
    if section_ids is not None and len(section_ids) == 1:
        wanted = section_ids[0]
        for section in doc.sections:
            if section.sec_id == wanted:
                payload["section"] = {
                    "sec_id": section.sec_id,
                    "title": section.title,
                    "role": section.role,
                    "insight": section.insight,
                    "body": section.body,
                    "examples": [
                        _knowledge_example_payload(example)
                        for example in section.examples
                    ],
                }
                break
    return payload


def _knowledge_mount_payload(store, conn, row, *, section_ids=None) -> dict:
    """单篇知识挂载载荷：元数据 + 教程正文（按章节顺序）+ 1 跳关系 + active_topics。"""
    k_slug = str(row["k_slug"])
    doc = _load_knowledge_doc(store, k_slug)
    if doc is None:
        raise ItemNotFoundError(f"知识文件缺失: {k_slug}")
    return _knowledge_payload_from_doc(conn, row, doc, section_ids=section_ids)


def _build_k_view_lines(result: dict) -> list:
    """td k view 整篇连贯渲染的行构建：教程全文一篇式输出，不暴露机器凭证。"""
    lines = [f"# {result.get('title', '')}"]
    aliases = [str(alias) for alias in result.get("aliases") or [] if str(alias)]
    updated = str(result.get("updated_at", "") or "")
    domain = str(result.get("domain", "") or "")
    meta_parts = []
    if domain:
        meta_parts.append(f"领域: {domain}")
    if aliases:
        meta_parts.append(f"概念标签: {' · '.join(aliases)}")
    if updated[:10]:
        meta_parts.append(f"更新: {updated[:10]}")
    if meta_parts:
        lines.append(" · ".join(meta_parts))
    summary = str(result.get("summary", "") or "")
    if summary:
        lines.append(f"> {summary}")
    valid_for = str(result.get("valid_for", "") or "")
    if valid_for:
        lines.append(f"适用边界: {valid_for}")
    sections = result.get("_sections")
    if sections is None:
        # 兜底：无结构化正文时按 text 逐行原样呈现
        lines.append("")
        lines.extend(str(result.get("text", "") or "").splitlines())
    else:
        for section in sections:
            lines.append("")
            lines.append(f"## {section.get('title', '')}")
            insight = str(section.get("insight", "") or "")
            if insight:
                lines.append(f"核心要点: {insight}")
            lines.extend(str(section.get("body", "") or "").splitlines())
            for example in section.get("examples") or []:
                lines.append("")
                lines.append(f"例：{example.get('title', '')}")
                lines.append(f"场景: {example.get('scenario', '')}")
                lines.append(f"结论: {example.get('takeaway', '')}")
    relations = result.get("relations") or []
    if relations:
        lines.append("")
        lines.append("关联知识:")
        for relation in relations:
            slug = str(relation.get("target_slug", "") or "")
            title = str(relation.get("target_title", "") or "")
            note = str(relation.get("note", "") or "")
            line = f"- {slug}（{title}）" if title else f"- {slug}"
            if note:
                line = f"{line}: {note}"
            lines.append(line)
    active_topics = result.get("active_topics") or []
    if active_topics:
        lines.append("")
        lines.append("绑定主题:")
        for topic in active_topics:
            topic_id = str(topic.get("topic_id", "") or "")
            title = str(topic.get("title", "") or "")
            lines.append(
                f"- {topic_id}（{title}）" if title else f"- {topic_id}"
            )
    mode = result.get("extensions_mode")
    if mode is not None:
        extensions = result.get("extensions") or []
        if mode == "inline":
            for payload in result.get("_extension_docs") or []:
                lines.append("")
                lines.append("---")
                lines.extend(_build_k_view_lines(payload))
        elif mode in ("fused", "degraded") and extensions:
            lines.append("")
            lines.append("伴生扩展:")
            for entry in extensions:
                label = (
                    f"- {entry.get('k_slug', '')}"
                    f"（{entry.get('title', '')}）"
                    f" · {entry.get('rendered_chars', 0)} 字"
                )
                status = str(entry.get("status", "ok"))
                if status != "ok":
                    label += f" · {status}"
                lines.append(label)
    # warnings 与阅读导出路径行对所有 k view 输出生效（含无 --with-extensions 的单文档导出）。
    for warning in result.get("warnings") or []:
        lines.append(f"⚠ {warning}")
    exported = result.get("exported_reader_path")
    if exported:
        lines.append(f"临时阅读文档: {exported}")
    return lines


def _knowledge_rendered_chars(payload: dict) -> int:
    """连贯文本度量（与 `_build_k_view_lines` 同一文本基座）的字符数。"""
    return len("\n".join(_build_k_view_lines(payload)))


def _knowledge_extensions(store, conn, main_row) -> tuple[list, list, list]:
    """1 跳入向 `extends` 伴生（fail-soft）：返回 (entries, docs, warnings)。

    经 `knowledge_target_uids` 吸收闭包穿透、按 `src_k_uid` 去重、按
    `(updated_at ASC, k_slug ASC)` 排序；单个伴生的缺失/损坏绝不使主文档读取失败。
    """
    main_uid = str(main_row["k_uid"])
    target_uids = knowledge_target_uids(conn, main_uid)
    marks = ",".join("?" * len(target_uids))
    rows = conn.execute(
        f"SELECT {_KNOWLEDGE_COLUMNS}, e.note AS edge_note"
        " FROM knowledge_edges e"
        " JOIN knowledge_docs d ON d.k_uid=e.src_k_uid"
        f" WHERE e.rel_type='extends' AND e.dst_k_uid IN ({marks})"
        " AND e.src_k_uid <> ?"
        " ORDER BY d.updated_at ASC, d.k_slug ASC",
        (*target_uids, main_uid),
    ).fetchall()
    entries: list = []
    docs: list = []
    warnings: list = []
    seen: set = set()
    for row in rows:
        uid = str(row["k_uid"])
        if uid in seen:
            continue
        seen.add(uid)
        slug = str(row["k_slug"])
        entry = {
            "k_uid": uid,
            "k_slug": slug,
            "title": str(row["title"]),
            "summary": str(row["summary"]),
            "note": str(row["edge_note"] or ""),
            "section_count": len(_knowledge_outline(row)),
            "rendered_chars": 0,
            "status": "ok",
        }
        path = store.knowledge_dir / f"{slug}.md"
        doc = None
        if not path.is_file():
            entry["status"] = "missing"
            warnings.append(f"伴生知识缺失: {slug}")
        else:
            try:
                doc = parse_knowledge_md(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                entry["status"] = "corrupt"
                warnings.append(f"伴生知识不可解析: {slug}")
        if doc is not None:
            payload = _knowledge_payload_from_doc(conn, row, doc)
            entry["rendered_chars"] = _knowledge_rendered_chars(payload)
            docs.append(payload)
        entries.append(entry)
    return entries, docs, warnings


def _knowledge_extensions_mode(
    raw_count: int, ok_count: int, main_chars: int, ok_ext_chars: int, max_chars: int
) -> str:
    """4 态确定性熔断：none / degraded / inline / fused。"""
    if raw_count == 0:
        return "none"
    if ok_count == 0:
        return "degraded"
    if ok_count <= 2 and main_chars + ok_ext_chars <= max_chars:
        return "inline"
    return "fused"


_K_READER_SENTINEL = (
    "<!-- topicdock-reader-export: read-only human copy; "
    "do not ingest into td k save -->"
)


_K_VIEW_EXTENSION_KEYS = (
    "extensions", "extensions_mode", "warnings", "extension_docs",
    "exported_reader_path", "_extension_docs",
)


def _build_k_reader_markdown(result: dict) -> str:
    """完整不折行阅读 Markdown：哨兵首行 + 主文档 + 全部可读 1 跳伴生。"""
    main_view = {
        key: value for key, value in result.items()
        if key not in _K_VIEW_EXTENSION_KEYS
    }
    blocks = ["\n".join(_build_k_view_lines(main_view))]
    for payload in result.get("_extension_docs") or []:
        blocks.append("\n".join(_build_k_view_lines(payload)))
    return _K_READER_SENTINEL + "\n\n" + "\n\n".join(blocks) + "\n"


def _k_reader_export_target(store, k_slug: str):
    """实时解析临时根与目标路径：返回 (directory, target, store_root_real)。"""
    import tempfile

    tmp_root = (
        os.environ.get("TMPDIR")
        or os.environ.get("TEMP")
        or os.environ.get("TMP")
        or tempfile.gettempdir()
    )
    directory = Path(tmp_root) / "topicdock-reader"
    store_root_real = os.path.realpath(str(store.root))
    hash8 = hashlib.sha256(store_root_real.encode("utf-8")).hexdigest()[:8]
    return directory, directory / f"{hash8}-{k_slug}.md", store_root_real


def _export_k_reader(store, markdown: str, k_slug: str):
    """锁外安全导出：失败返回 (None, warning)，绝不抛出。"""
    try:
        import tempfile

        directory, target, store_root_real = _k_reader_export_target(store, k_slug)
        created = not directory.exists()
        if created:
            directory.mkdir(mode=0o700)
            os.chmod(str(directory), 0o700)
        info = os.lstat(str(directory))
        if os.path.islink(str(directory)) or not os.path.isdir(str(directory)):
            raise OSError("阅读临时目录不是真实目录")
        if os.name == "posix" and (
            info.st_uid != os.geteuid() or (info.st_mode & 0o777) != 0o700
        ):
            raise OSError("阅读临时目录属主或权限不安全")
        target_real = os.path.realpath(str(target))
        if (
            target_real == store_root_real
            or target_real.startswith(store_root_real + os.sep)
        ):
            raise OSError("阅读临时目标位于 store 内")
        if os.path.islink(str(target)):
            raise OSError("阅读临时目标是符号链接")
        fd, sibling = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(directory))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(markdown)
            os.chmod(sibling, 0o600)
            os.replace(sibling, str(target))
        except BaseException:
            try:
                os.unlink(sibling)
            except OSError:
                pass
            raise
        return os.path.abspath(str(target)), None
    except (OSError, ValueError) as exc:
        return None, f"阅读临时导出失败: {exc}"


def _strip_internal_payload(payload: dict) -> dict:
    """嵌入用载荷剥离 `_` 前缀内部键（`_sections` 等仅供渲染层消费）。"""
    return {
        key: value for key, value in payload.items()
        if not str(key).startswith("_")
    }


def _knowledge_outline_payload(conn, row) -> dict:
    """`--outline`：标题/概念标签/适用边界 + k.1..k.n 章节目录与操作引导（0 open）。"""
    payload = _knowledge_row_base(row)
    rows = conn.execute(_KNOWLEDGE_LIST_SQL).fetchall()
    position = next(
        (offset for offset, entry in enumerate(rows, 1)
         if str(entry["k_uid"]) == payload["k_uid"]),
        1,
    )
    payload["status"] = "OK"
    payload["outline"] = [
        {
            "index": f"{position}.{offset}",
            "sec_id": str(entry.get("sec_id", "")),
            "title": str(entry.get("title", "")),
            "role": str(entry.get("role", "")),
            "insight": str(entry.get("insight", "")),
        }
        for offset, entry in enumerate(_knowledge_outline(row), 1)
    ]
    payload["hint"] = (
        f"看 {position}.1 精读单节；td k use {position} 挂载全文"
    )
    return payload


def _knowledge_list_payload(conn, args) -> dict:
    page = int(getattr(args, "page", None) or 1)
    page_size = int(getattr(args, "page_size", None) or 10)
    if page < 1:
        page = 1
    if page_size < 1:
        page_size = 10
    detail = getattr(args, "detail", None) or "compact"
    rows = _knowledge_list_rows(
        conn, getattr(args, "domain", None), getattr(args, "filter", None)
    )
    total = len(rows)
    if getattr(args, "all", False):
        page, page_size = 1, total
    start = (page - 1) * page_size
    items: list = []
    outlines: dict = {}
    for index, row in rows[start:start + page_size]:
        outline = _knowledge_outline(row)
        outlines[str(index)] = outline
        item = {
            "index": index,
            "k_uid": str(row["k_uid"]),
            "k_slug": str(row["k_slug"]),
            "title": str(row["title"]),
            "domain": str(row["domain"]),
            "aliases": _knowledge_aliases(row),
            "summary": str(row["summary"]),
            "section_count": len(outline),
            "updated_at": str(row["updated_at"]),
        }
        if detail == "expanded":
            item["outline"] = outline
        items.append(item)
    payload = {
        "status": "OK", "page": page, "page_size": page_size, "total": total,
        "domains": _knowledge_domain_counts(conn), "items": items,
        "_outlines": outlines, "_detail": detail,
    }
    library_total = conn.execute(
        "SELECT COUNT(*) FROM knowledge_docs"
    ).fetchone()[0]
    if library_total == 0:
        payload["hint"] = "知识库为空：先用 td k save 收录第一篇教程"
    elif total == 0:
        payload["hint"] = (
            "无匹配知识：调整 --domain/--filter，或用 td k list 查看全部"
        )
    elif not items:
        pages = max(1, (total + page_size - 1) // page_size) if page_size else 1
        payload["hint"] = (
            f"本页无数据：共 {pages} 页，请回第 1 页（--page 1）"
        )
    return payload


def cmd_k_list_locked(store, conn, args) -> dict:
    return _knowledge_list_payload(conn, args)


def cmd_k_list(args) -> tuple[dict, int]:
    """`td k list [--domain] [--filter] [--page] [--page-size] [--all] [--detail]`。"""
    store, early = _read_command_common(args)
    if early is not None:
        return early
    with store.exclusive_lock():
        conn, _reports = ensure_store_healthy(store)
        try:
            result = cmd_k_list_locked(store, conn, args)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return result, EXIT_OK


def cmd_k_use_locked(store, conn, args) -> dict:
    selector = getattr(args, "selector", None)
    if selector is None or str(selector) == "":
        total = conn.execute("SELECT COUNT(*) FROM knowledge_docs").fetchone()[0]
        if total == 0:
            return {
                "status": "OK", "page": 1, "page_size": 10, "total": 0,
                "domains": {}, "items": [],
                "hint": "知识库为空：先用 td k save 收录第一篇教程",
                "_outlines": {}, "_detail": "compact",
            }
        if total == 1:
            row = conn.execute(_KNOWLEDGE_LIST_SQL).fetchone()
            section_ids = _knowledge_section_ids(args, row, None)
            return _knowledge_mount_payload(store, conn, row, section_ids=section_ids)
        return _knowledge_list_payload(conn, args)
    row, ordinal = _resolve_knowledge_selector(conn, selector)
    section_ids = _knowledge_section_ids(args, row, ordinal)
    return _knowledge_mount_payload(store, conn, row, section_ids=section_ids)


def cmd_k_use(args) -> tuple[dict, int]:
    """`td k use [<k_slug|index|index.sec>] [--section <S1,S2>]`。"""
    store, early = _read_command_common(args)
    if early is not None:
        return early
    record_knowledge = None
    with store.exclusive_lock():
        conn, _reports = ensure_store_healthy(store)
        try:
            result = cmd_k_use_locked(store, conn, args)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        if (
            isinstance(result, dict)
            and result.get("k_uid")
            and result.get("head_rev_oid")
            and isinstance(result.get("text"), str)
        ):
            record_knowledge = _watermark_knowledge_update(
                result["k_uid"],
                result.get("k_slug"),
                result["head_rev_oid"],
                result.get("base_sha"),
                mode="read",
                known_extensions=_incoming_extends_sources(conn, result["k_uid"]),
                active=True,
            )
    if record_knowledge is not None:
        _record_session_watermark(store, knowledge=[record_knowledge])
    return result, EXIT_OK


def _selector_targets_section(selector) -> bool:
    """selector 是否为 `index.sec` / `slug.sec` 形式的节切片。"""
    text = str(selector or "").strip()
    matched = _KNOWLEDGE_SELECTOR_RE.fullmatch(text)
    if matched is not None:
        return matched.group(2) is not None
    if "." in text:
        return text.rpartition(".")[2].isdigit()
    return False


def _validate_k_view_flags(args) -> None:
    """k view 旗标组合守卫（handler 级，INVALID_INPUT exit 7）。"""
    with_ext = bool(getattr(args, "with_extensions", False))
    outline = bool(getattr(args, "outline", False))
    max_chars = getattr(args, "max_chars", None)
    export_reader = bool(getattr(args, "export_reader", False))
    export_auto = bool(getattr(args, "export_reader_auto", False))
    if with_ext and outline:
        raise InvalidInput("--with-extensions 不能与 --outline 组合")
    if with_ext and (
        getattr(args, "section", None)
        or _selector_targets_section(getattr(args, "selector", None))
    ):
        raise InvalidInput("--with-extensions 仅支持整篇阅读，不能与节切片组合")
    if max_chars is not None and not with_ext:
        raise InvalidInput("--max-chars 需要与 --with-extensions 一起使用")
    if max_chars is not None and int(max_chars) < 1000:
        raise InvalidInput("--max-chars 不得小于 1000")
    if export_auto and not with_ext:
        raise InvalidInput("--export-reader-auto 需要与 --with-extensions 一起使用")
    if (export_reader or export_auto) and outline:
        raise InvalidInput("阅读文档导出不能与 --outline 组合")


def _k_view_export_will_run(args, result) -> bool:
    if getattr(args, "export_reader", False):
        return True
    return (
        bool(getattr(args, "export_reader_auto", False))
        and result.get("extensions_mode") == "fused"
    )


def cmd_k_view_locked(store, conn, args) -> dict:
    row, ordinal = _resolve_knowledge_selector(
        conn, getattr(args, "selector", None)
    )
    section_ids = _knowledge_section_ids(args, row, ordinal)
    if getattr(args, "outline", False) and section_ids is None:
        return _knowledge_outline_payload(conn, row)
    result = _knowledge_mount_payload(store, conn, row, section_ids=section_ids)
    if getattr(args, "with_extensions", False):
        max_chars = getattr(args, "max_chars", None)
        if max_chars is None:
            max_chars = 12000
        extensions, docs, warnings = _knowledge_extensions(store, conn, row)
        main_chars = _knowledge_rendered_chars(result)
        ok_entries = [entry for entry in extensions if entry["status"] == "ok"]
        ok_ext_chars = sum(int(entry["rendered_chars"]) for entry in ok_entries)
        mode = _knowledge_extensions_mode(
            len(extensions), len(ok_entries), main_chars, ok_ext_chars,
            int(max_chars),
        )
        result["extensions"] = extensions
        result["extensions_mode"] = mode
        result["warnings"] = warnings
        result["_extension_docs"] = docs
        if mode == "inline":
            result["extension_docs"] = [
                _strip_internal_payload(payload) for payload in docs
            ]
    if _k_view_export_will_run(args, result):
        result["_reader_markdown"] = _build_k_reader_markdown(result)
    return result


def cmd_k_view(args) -> tuple[dict, int]:
    """`td k view <k_slug|index|index.sec> [--outline] [--section]`。"""
    _validate_k_view_flags(args)
    store, early = _read_command_common(args)
    if early is not None:
        return early
    record_knowledge = None
    with store.exclusive_lock():
        conn, _reports = ensure_store_healthy(store)
        try:
            result = cmd_k_view_locked(store, conn, args)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        if (
            isinstance(result, dict)
            and result.get("k_uid")
            and result.get("head_rev_oid")
            and isinstance(result.get("text"), str)
            and "section" not in result
            and not getattr(args, "outline", False)
        ):
            record_knowledge = _watermark_knowledge_update(
                result["k_uid"],
                result.get("k_slug"),
                result["head_rev_oid"],
                result.get("base_sha"),
                mode="read",
                known_extensions=_incoming_extends_sources(conn, result["k_uid"]),
                active=True,
            )
    markdown = result.pop("_reader_markdown", None)
    if markdown is not None:
        exported, warning = _export_k_reader(
            store, markdown, str(result.get("k_slug", ""))
        )
        if warning is None:
            result["exported_reader_path"] = exported
        else:
            result["exported_reader_path"] = None
            result.setdefault("warnings", []).append(warning)
    if record_knowledge is not None:
        _record_session_watermark(store, knowledge=[record_knowledge])
    return result, EXIT_OK


def _shrink_card_text(text: str) -> str:
    body = text[:-1] if text.endswith("…") else text
    if not body:
        return ""  # 已无可截字符：返回空串让所有收缩循环必然终止
    return body[:-1] + "…"


def _card_size(card: dict) -> int:
    return len(json.dumps(card, ensure_ascii=False, indent=2).encode("utf-8"))


def _knowledge_extends_slug(conn, k_uid: str):
    """伴生标记：外出 `extends` 经吸收闭包解析、目标非自身时的字典序最小 k_slug。"""
    rows = conn.execute(
        "SELECT dst_k_uid, dst_slug FROM knowledge_edges"
        " WHERE src_k_uid=? AND rel_type='extends' ORDER BY dst_slug",
        (str(k_uid),),
    ).fetchall()
    slugs: list = []
    for row in rows:
        dst_uid = str(row["dst_k_uid"])
        resolved = _knowledge_absorbed_target(conn, dst_uid)
        candidate_uid = resolved if resolved is not None else dst_uid
        if candidate_uid == str(k_uid):
            continue  # 自边 / 吸收回自身：忽略
        slug = str(row["dst_slug"] or "")
        if resolved is not None:
            live = conn.execute(
                "SELECT k_slug FROM knowledge_docs WHERE k_uid=?", (resolved,)
            ).fetchone()
            if live is not None:
                slug = str(live["k_slug"])
        if slug:
            slugs.append(slug)
    return min(slugs) if slugs else None


def _project_knowledge_match_card(
    row, limit: int = 1450, *, extends_slug=None
) -> dict:
    """自截断紧凑 L1 脉络卡：独立 indent=2 严格 ≤1450B（依次截 outline/valid_for/summary）。

    伴生文档（外出 `extends` 解析目标非自身）在 aliases 之后、title 之前附加
    `extends_slug`；非伴生文档省略该键，单参调用行为不变。
    """
    outline = [
        f"{str(entry.get('sec_id', ''))}: {str(entry.get('title', ''))}"
        for entry in _knowledge_outline(row)
    ]
    card = {
        "k_uid": str(row["k_uid"]),
        "k_slug": str(row["k_slug"]),
        "title": str(row["title"]),
        "domain": str(row["domain"]),
        "aliases": _knowledge_aliases(row),
    }
    if extends_slug is not None:
        card["extends_slug"] = str(extends_slug)
    card.update({
        "summary": str(row["summary"]),
        "valid_for": str(row["valid_for"]),
        "tier": str(row["tier"]),
        "matched_terms": int(row["matched_terms"]),
        "score": row["score"],
        "head_rev_oid": str(row["head_rev_oid"]),
        "outline": outline,
    })
    while _card_size(card) > limit and card["outline"]:
        last = card["outline"][-1]
        if len(last) <= 2:
            card["outline"].pop()
        else:
            card["outline"][-1] = _shrink_card_text(last)
    for field in ("valid_for", "summary"):
        while _card_size(card) > limit and card[field]:
            card[field] = _shrink_card_text(card[field])
    while _card_size(card) > limit and card["aliases"]:
        if len(card["aliases"]) > 1:
            card["aliases"].pop()
        else:
            card["aliases"][0] = _shrink_card_text(card["aliases"][0])
            if not card["aliases"][0]:
                card["aliases"].pop()
    while _card_size(card) > limit and card.get("extends_slug"):
        card["extends_slug"] = _shrink_card_text(card["extends_slug"])
        if not card["extends_slug"]:
            card.pop("extends_slug", None)
    for field in ("title", "domain", "k_slug"):
        while _card_size(card) > limit and card[field]:
            card[field] = _shrink_card_text(card[field])
    return card


def _knowledge_match_query(conn, queries, tier, domain=None):
    """知识分栏分层召回复用：返回 (Top≤5 卡片, recall, hint)。"""
    combined = match_knowledge(
        conn, [str(query) for query in queries], tier="any", domain=domain
    )
    allowed = {
        "all": {"all"}, "partial": {"all", "partial"},
        "any": {"all", "partial", "any"},
    }.get(tier or "all", {"all"})
    selected = [entry for entry in combined if entry.get("tier") in allowed]
    cards = [
        _project_knowledge_match_card(
            entry,
            extends_slug=_knowledge_extends_slug(conn, str(entry["k_uid"])),
        )
        for entry in selected[:5]
    ]
    total = conn.execute("SELECT COUNT(*) FROM knowledge_docs").fetchone()[0]
    recall = {
        "all_terms": sum(1 for entry in combined if entry["tier"] == "all"),
        "partial": sum(1 for entry in combined if entry["tier"] == "partial"),
        "any_term": len(combined),
        "total": total,
        "returned": len(selected),
    }
    return cards, recall, _match_hint(recall)


def cmd_k_match_locked(store, conn, args) -> dict:
    queries = [str(query) for query in (getattr(args, "query", None) or [])]
    if not queries:
        raise InvalidInput("k match 至少需要一个 --query 查询词")
    tier = getattr(args, "tier", None) or "all"
    cards, recall, hint = _knowledge_match_query(
        conn, queries, tier, getattr(args, "domain", None)
    )
    payload = {"status": "OK", "knowledge": cards, "recall": recall}
    if hint is not None:
        payload["hint"] = hint
    return payload


def cmd_k_match(args) -> tuple[dict, int]:
    """`td k match --query <kw> [...] [--domain <d>] [--tier all|partial|any]`。"""
    store, early = _read_command_common(args)
    if early is not None:
        return early
    with store.exclusive_lock():
        conn, _reports = ensure_store_healthy(store)
        try:
            result = cmd_k_match_locked(store, conn, args)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return result, EXIT_OK


def _bound_knowledge_texts(store, conn, refs, *, section_ids=None) -> list:
    """按绑定引用顺序内联知识正文（仅存活文档；0 写盘）。"""
    entries: list = []
    for ref in refs:
        row = conn.execute(
            f"SELECT {_KNOWLEDGE_COLUMNS} FROM knowledge_docs WHERE k_slug=?",
            (str(ref.get("k_slug", "")),),
        ).fetchone()
        if row is None:
            continue
        entries.append(
            _strip_internal_payload(
                _knowledge_mount_payload(store, conn, row, section_ids=section_ids)
            )
        )
    return entries


def _knowledge_outline_entry(conn, k_slug: str) -> dict | None:
    row = conn.execute(
        f"SELECT {_KNOWLEDGE_COLUMNS} FROM knowledge_docs WHERE k_slug=?",
        (str(k_slug),),
    ).fetchone()
    if row is None:
        return None
    base = _knowledge_row_base(row)
    base["outline"] = _knowledge_outline(row)
    return base


def _attach_knowledge_inline(store, conn, payload: dict, args) -> dict:
    """`td use --knowledge <outline|full|none|k_slug[:sec_id],...>` 同轮内联。"""
    spec = getattr(args, "knowledge", None)
    if spec is None or str(spec).strip() in ("", "none"):
        return payload
    text = str(spec).strip()
    refs = payload.get("bound_knowledge") or []
    if text == "outline":
        entries = []
        for ref in refs:
            entry = _knowledge_outline_entry(conn, ref.get("k_slug", ""))
            if entry is not None:
                entries.append(entry)
        payload["knowledge"] = entries
        return payload
    if text == "full":
        payload["knowledge"] = _bound_knowledge_texts(store, conn, refs)
        return payload
    entries = []
    for chunk in text.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        slug, _sep, sec_id = chunk.partition(":")
        section_ids = [sec_id.strip()] if sec_id.strip() else None
        row = conn.execute(
            f"SELECT {_KNOWLEDGE_COLUMNS} FROM knowledge_docs WHERE k_slug=?",
            (slug,),
        ).fetchone()
        if row is None:
            raise ItemNotFoundError(f"知识不存在: {slug}")
        _validate_knowledge_section_ids(row, section_ids)
        entries.append(
            _strip_internal_payload(
                _knowledge_mount_payload(store, conn, row, section_ids=section_ids)
            )
        )
    payload["knowledge"] = entries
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
    _set_knowledge_refs_header(
        header,
        _merge_knowledge_ref_lists(
            chain_dst[-1].hop.header.get("knowledge_refs"),
            chain_src[-1].hop.header.get("knowledge_refs"),
        ),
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
    delete_topic_knowledge_refs(conn, [src_id])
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
        "_deferred": [src_md_path, *committed["deferred"]],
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
            upsert_tombstone_row(conn, topic_id, ledger[topic_id])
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
    知识扩展：`new_krev_oid` / `new_krev_oids` / `k_entries[*].new_rev_oid`
    或 `tombstone_oids` 任一命中封板台账 → 同样恒拦截。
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
    value = payload.get("new_krev_oid")
    if isinstance(value, str) and value:
        candidates.append(value)
    value = payload.get("new_krev_oids")
    if isinstance(value, list):
        candidates.extend(oid for oid in value if isinstance(oid, str) and oid)
    value = payload.get("tombstone_oids")
    if isinstance(value, list):
        candidates.extend(oid for oid in value if isinstance(oid, str) and oid)
    entries = payload.get("k_entries")
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            oid = entry.get("new_rev_oid")
            if isinstance(oid, str) and oid:
                candidates.append(oid)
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


def _undo_payload(store, conn, args) -> dict:
    """undo：D-P19 journal → 幂等绝对还原（恢复文件 + 删除新建 + rebuild 全库重算）。"""
    # N8a 写侧失败关闭必须先于空栈返回：损坏的墓碑台账下即使栈为空也不得返回 OK。
    _tombstones, tombstones_corrupt = read_tombstones_ledger(store)
    if tombstones_corrupt:
        raise InvalidInput(
            "UNDO_BLOCKED: 墓碑台账损坏（失败关闭），请先修复或删除 tombstones/index.json"
        )
    entry = pop_undo(conn)
    if entry is None:
        return {"status": "OK", "note": "回滚栈为空（LIMIT 3 已尽或从未写入）"}
    # 入口拒绝：journal 残留 = 上次回滚未完成——先 doctor/手动清理，不静默覆盖
    journal_path = store.root / ".topicdock-undo-pending.json"
    if journal_path.is_file():
        raise InvalidInput(
            "检测到未完成的回滚 journal（.topicdock-undo-pending.json）——"
            "上次 undo 中断后恢复计划未完成重放；请手动删除该文件后再撤销下一步"
        )
    try:
        payload = json.loads(entry["payload_json"]) if isinstance(
            entry.get("payload_json"), str
        ) else entry.get("payload", entry)
    except ValueError:
        payload = entry.get("payload", {})
    if not isinstance(payload, dict):
        payload = {}
    op_type = str(entry.get("op_type", ""))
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


def _knowledge_index_doctor_report(conn) -> dict:
    """无参 doctor 固定附加的 knowledge_index 巡检项；ok 时顺带 integrity-check。"""
    if _K_FTS_AVAILABLE is False:
        return {
            "name": "knowledge_index",
            "status": "unavailable",
            "detail": "SQLite 未启用 FTS5；知识索引不可用",
        }
    try:
        count = knowledge_index_health(conn)
    except sqlite3.DatabaseError as exc:
        return {
            "name": "knowledge_index",
            "status": "mismatch",
            "detail": f"完整性校验失败: {exc}",
        }
    return {
        "name": "knowledge_index",
        "status": "ok",
        "detail": f"{_KNOWLEDGE_INDEX_SCHEMA}，{count} 行，integrity-check 通过",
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
    """doctor [--rebuild]：无参 = 七步自愈巡检 + 封板台账/oid 漂移/双索引巡检；
    --rebuild = 强制冷重建（保留既有封板台账；存在日志时先尝试收敛）。"""
    if getattr(args, "rebuild", False):
        reports = rebuild_db_from_markdown(store)
        names = {check.get("name") for check in reports}
        if "tombstones_ledger" not in names:
            reports.append(_tombstones_ledger_report(store))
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
        if not any(check.get("name") == "knowledge_index" for check in reports):
            reports.append(_knowledge_index_doctor_report(conn))
        if not any(check.get("name") == "tombstones_ledger" for check in reports):
            reports.append(_tombstones_ledger_report(store))
        conn.commit()
    finally:
        conn.close()
    payload = {"status": "OK", "checks": reports}
    payload["sync_hook"] = _sync_hook_doctor_report()
    return payload


def cmd_merge(args) -> tuple[dict, int]:
    """`td merge <src> <dst> [--summary "..."]`（唯一入口之外的 DAG 合流写入）。"""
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
            record_spec = _record_spec_from_topic_merge(conn, result, prior_dst)
        except BaseException:
            record_spec = {}
    if record_spec:
        _record_session_watermark(store, **record_spec)
    return result, EXIT_OK


def cmd_delete(args) -> tuple[dict, int]:
    """`td delete <expr> [--dry-run] [--yes]`（预览表达式 / --yes 仅显式 id）。"""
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
    """`td undo [--force]`：弹出栈顶（LIMIT 3），绝对还原 + 高水位不回退。"""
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
    """`td doctor [--rebuild] [--pending status|forward|abort] [--yes]`（D6 脱困闭环）。"""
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
    """`td use [<topic_id|index>]` —— 挂载主题（无 selector 时列出候选）。"""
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
                known_bound_k=_bound_k_map_from_probe(
                    result.get("bound_knowledge") or []
                ),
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
                "note": "store 尚无主题：先调 td init / 首次 save 建档",
            }
        if len(rows) == 1:
            payload = _mount_topic(store, conn, rows[0]["topic_id"])
            payload["bound_knowledge"] = probe_knowledge_refs(
                conn, payload["topic_id"]
            )
            payload = _attach_knowledge_inline(store, conn, payload, args)
            return _attach_mount_traces(store, conn, payload, args, {})
        listing = _list_page(conn, page=1, page_size=10, filter_kw=None, show_all=False)
        listing["hint"] = "回复序号挂载对应主题；或用 --page 翻页 / --filter 过滤后再挂载"
        return listing
    row = _resolve_topic_selector(conn, selector)
    payload = _mount_topic(store, conn, row["topic_id"])
    payload["bound_knowledge"] = probe_knowledge_refs(conn, payload["topic_id"])
    payload = _attach_knowledge_inline(store, conn, payload, args)
    return _attach_mount_traces(store, conn, payload, args, {})


def cmd_list(args) -> tuple[dict, int]:
    """`td list [--page P] [--page-size N] [--all] [--filter <kw>]`。"""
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
    """`td view <topic_id|index> [--history]`。"""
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
    """`td view --hop <H_id>`：严格 own 链校验后渲染跳头 + 全部块。"""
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
        payload["bound_knowledge"] = probe_knowledge_refs(conn, topic_id)
        if getattr(args, "knowledge", False):
            payload["knowledge"] = _bound_knowledge_texts(
                store, conn, payload["bound_knowledge"]
            )
        return payload
    return {
        "status": "OK",
        "topic_id": topic_id,
        "history": _topic_history_entries(store, row, topic_id),
    }


def cmd_match(args) -> tuple[dict, int]:
    """`td match [--topic <kw> ...] [--tier all|partial|any] [--recent]`。"""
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
            "或用 td match --recent / td list 查看现有主题。"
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
    queries = getattr(args, "topic", None) or []
    recent = bool(getattr(args, "recent", False))
    tier = getattr(args, "tier", None)
    scope = getattr(args, "scope", None) or "all"
    if recent and tier is not None:
        raise InvalidInput("--recent 与 --tier 不能同时使用")
    if recent and scope == "knowledge":
        raise InvalidInput("--recent 仅适用于主题分栏，不能与 --scope knowledge 同用")
    if not queries and not recent:
        raise InvalidInput("match 至少需要一个 --topic 查询词，或使用 --recent")
    trace_spec = getattr(args, "trace", None)
    if trace_spec is not None:
        _validate_trace_spec(trace_spec)
    if scope == "knowledge":
        tokens = set()
        for query in queries:
            tokens |= tokenize(query)
        if not tokens:
            raise InvalidInput("查询词没有可索引的词元")
        if len(tokens) > MAX_QUERY_TOKENS:
            raise InvalidInput(
                f"查询词元数 {len(tokens)} 超过上限 {MAX_QUERY_TOKENS}"
            )
        cards, recall, hint = _knowledge_match_query(
            conn, queries, tier or "all"
        )
        payload = {"status": "OK", "knowledge": cards, "recall": recall}
        if hint is not None:
            payload["hint"] = hint
        return payload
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
    if scope == "all":
        if recent:
            payload["knowledge"] = []
        else:
            try:
                cards, _recall, _hint = _knowledge_match_query(
                    conn, queries, tier or "all"
                )
                payload["knowledge"] = cards
            except MatchIndexUnavailable:
                payload["knowledge"] = []
                payload["knowledge_unavailable"] = True
    return payload


def cmd_trace(args) -> tuple[dict, int]:
    """`td trace <topic_id> <item_id>`。"""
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




# ---------- M6：td k delete / td k merge / td export / td import（C4/C5、F3/F4、QS-K6） ----------

_KNOWLEDGE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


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


def _covered_oids_for_doc(doc) -> list:
    oids = [
        str(doc.head_rev_oid),
        *[str(oid) for oid in doc.ancestor_oids],
        *[str(oid) for oid in doc.parent_oids],
    ]
    return [oid for oid in dict.fromkeys(oids) if oid]


def _interleave_ordered(*lists) -> list:
    """保序交错去重（K_loc/K_in 双亲血统合流用，绝不乱序）。"""
    out: list = []
    seen: set = set()
    length = max((len(items) for items in lists), default=0)
    for index in range(length):
        for items in lists:
            if index >= len(items):
                continue
            item = str(items[index])
            if item and item not in seen:
                seen.add(item)
                out.append(item)
    return out


def _krev_names_for_oids(store, oids) -> list:
    names: list = []
    wanted = {str(oid)[3:19] for oid in oids if str(oid)}
    if not wanted or not store.k_revs_dir.is_dir():
        return names
    for path in sorted(store.k_revs_dir.iterdir()):
        if not path.is_file() or not path.name.startswith("krev-"):
            continue
        if not path.name.endswith(".md"):
            continue
        if path.name[5:-3] in wanted:
            names.append(path.name)
    return names


def _knowledge_row_full(conn, k_uid: str):
    return conn.execute(
        "SELECT * FROM knowledge_docs WHERE k_uid=?", (str(k_uid),)
    ).fetchone()


def _relation_resolves_into(conn, relation, targets: set) -> bool:
    """关系目标解析后是否落入 `targets`（吸收闭包穿透；解析失败按孤儿保留）。"""
    target_uid = str(relation.get("target_uid", ""))
    if target_uid in targets:
        return True
    resolved = _knowledge_absorbed_target(conn, target_uid)
    return resolved is not None and resolved in targets


def _knowledge_delete_refs(conn, k_uid: str) -> tuple[list, list]:
    topics = [
        {"topic_id": str(row["topic_id"]), "title": str(row["title"])}
        for row in conn.execute(
            "SELECT r.topic_id, t.title FROM topic_knowledge_refs r"
            " JOIN topics t ON t.topic_id=r.topic_id"
            " WHERE r.k_uid=? ORDER BY r.topic_id",
            (str(k_uid),),
        ).fetchall()
    ]
    targets = knowledge_target_uids(conn, str(k_uid))
    marks = ",".join("?" * len(targets))
    knowledge = [
        {"k_slug": str(row["k_slug"]), "rel_type": str(row["rel_type"])}
        for row in conn.execute(
            "SELECT DISTINCT d.k_slug, e.rel_type FROM knowledge_edges e"
            " JOIN knowledge_docs d ON d.k_uid=e.src_k_uid"
            f" WHERE e.dst_k_uid IN ({marks}) AND e.src_k_uid != ?"
            " ORDER BY d.k_slug, e.rel_type",
            [*targets, str(k_uid)],
        ).fetchall()
    ]
    return topics, knowledge


def _k_delete_parse_expression(conn, expr: str) -> list:
    """`2,4~6` / `keep 1,3` → `[(全局编号, row)]`（与 td k list 同序号空间）。"""
    rows = _knowledge_indexed_rows(conn)
    total = len(rows)
    raw = str(expr).strip()
    keep_mode = raw.startswith("keep ")
    body = raw[len("keep "):].strip() if keep_mode else raw
    if not body:
        raise InvalidInput("删除表达式为空")
    indices: set = set()
    for chunk in body.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        matched = re.fullmatch(r"(\d+)~(\d+)", chunk)
        if matched is not None:
            lo, hi = int(matched.group(1)), int(matched.group(2))
            if lo > hi:
                lo, hi = hi, lo
            indices.update(range(lo, hi + 1))
        elif chunk.isdigit():
            indices.add(int(chunk))
        else:
            raise InvalidInput(f"删除表达式序号非法: {chunk!r}")
    for index in indices:
        if index < 1 or index > total:
            raise InvalidInput(f"序号超出知识列表范围: {index}")
    if keep_mode:
        selected = [
            (index, row) for index, row in enumerate(rows, 1)
            if index not in indices
        ]
    else:
        selected = [rows[index - 1] for index in sorted(indices)]
    if not selected:
        raise InvalidInput("表达式解析结果为空知识集")
    return selected


def _k_delete_doc(store, row):
    doc = _load_knowledge_doc(store, str(row["k_slug"]))
    if doc is not None:
        return doc
    raw_ancestors = ""
    if "ancestor_oids_json" in row.keys():
        raw_ancestors = str(row["ancestor_oids_json"] or "[]")
    try:
        ancestor_oids = json.loads(raw_ancestors or "[]")
    except (TypeError, ValueError):
        ancestor_oids = []
    return KnowledgeDoc(
        k_uid=str(row["k_uid"]),
        k_slug=str(row["k_slug"]),
        rev_seq=int(row["rev_seq"]),
        head_rev_oid=str(row["head_rev_oid"]),
        ancestor_oids=[str(oid) for oid in ancestor_oids if isinstance(oid, str)],
    )


def _k_delete_item(
    store, conn, index: int, row, published: set, published_corrupt: bool = False
) -> dict:
    doc = _k_delete_doc(store, row)
    covered = _covered_oids_for_doc(doc)
    exported = published_corrupt or any(oid in published for oid in covered)
    topics, knowledge = _knowledge_delete_refs(conn, str(row["k_uid"]))
    return {
        "index": index,
        "k_uid": str(row["k_uid"]),
        "k_slug": str(row["k_slug"]),
        "title": str(row["title"]),
        "domain": str(row["domain"]),
        "rev_seq": int(row["rev_seq"]),
        "head_rev_oid": str(row["head_rev_oid"]),
        "exported": exported,
        "referenced_by_topics": topics,
        "referenced_by_knowledge": knowledge,
        "exclusive_revs": _krev_names_for_oids(store, [str(doc.head_rev_oid)]),
    }


def _k_delete_payload(store, conn, args) -> dict:
    expr = str(getattr(args, "expr", "") or "")
    explicit = bool(getattr(args, "yes", False))
    execute = explicit and not bool(getattr(args, "dry_run", False))
    # 封板台账损坏不阻塞删除预览/执行（D7a 保守写墓碑；undo 侧恒拦截）
    published, published_corrupt = read_published_oids(store)
    if explicit:
        slugs = [part.strip() for part in expr.split(",") if part.strip()]
        if not slugs:
            raise InvalidInput("--yes 需要显式 k_slug 列表")
        indexed = {
            str(row["k_slug"]): (index, row)
            for index, row in _knowledge_indexed_rows(conn)
        }
        selected = []
        for slug in slugs:
            if _KNOWLEDGE_SLUG_RE.fullmatch(slug) is None:
                raise InvalidInput(f"k_slug 非法: {slug!r}")
            if slug not in indexed:
                raise ItemNotFoundError(f"知识不存在: {slug}")
            selected.append(indexed[slug])
    else:
        selected = _k_delete_parse_expression(conn, expr)

    if not execute:
        items = [
            _k_delete_item(store, conn, index, row, published, published_corrupt)
            for index, row in selected
        ]
        return {
            "status": "OK", "dry_run": True, "count": len(items), "items": items,
        }

    ledger = read_tombstone_ledger_strict(store)
    docs = {str(row["k_uid"]): _k_delete_doc(store, row) for _, row in selected}

    def _exported(doc) -> bool:
        # D7a：封板台账损坏期保守视为已导出；否则逐条命中封板集合
        return published_corrupt or any(
            oid in published for oid in _covered_oids_for_doc(doc)
        )

    needs_ledger = any(doc is not None and _exported(doc) for doc in docs.values())
    plan = plan_k_cascade(conn, store, list(docs))
    pre_files = dict(plan.pre_files)
    created: list = []
    if needs_ledger:
        _snapshot_tombstone_ledger(store, pre_files, created)
    expected_ledger_sha = file_sha256(store.tombstones_path)
    apply_k_cascade(conn, plan)

    tombstone_oids: list = []
    written: list = []
    krev_names: set = set()
    for _, row in selected:
        uid = str(row["k_uid"])
        slug = str(row["k_slug"])
        doc = docs[uid]
        covered = _covered_oids_for_doc(doc)
        krev_names.update(_krev_names_for_oids(store, [str(doc.head_rev_oid)]))
        if not _exported(doc):
            continue
        entry = {
            "kind": "knowledge",
            "slug": slug,
            "deleted_at": _utc_now(),
            "max_rev_seq": int(doc.rev_seq),
            "last_rev_oid": str(doc.head_rev_oid),
            "covered_oids": covered,
            "absorbed_uids": [str(item) for item in doc.absorbed_uids],
            "merged_into_uid": "",
        }
        ledger[uid] = _merge_tombstone_entry(ledger.get(uid), entry)
        upsert_tombstone_row(conn, uid, ledger[uid])
        tombstone_oids.append(
            _tombstone_oid("knowledge", uid, entry["last_rev_oid"])
        )
        written.append(slug)

    uids = [str(row["k_uid"]) for _, row in selected]
    undo_payload = {
        "pre_files": pre_files, "post_hashes": {}, "created": created,
        "deleted_uids": uids,
    }
    if tombstone_oids:
        undo_payload["tombstone_oids"] = tombstone_oids
    deferred = [Path(path) for path in plan.md_paths]
    for name in sorted(krev_names):
        path = store.k_revs_dir / name
        if path.is_file():
            deferred.append(path)
    pending = None
    if written:
        # commit 前落盘：台账写入与 deferred 删除延后到 commit 成功之后
        pending = {
            "v": _TOMBSTONE_PENDING_VERSION,
            "op": "k_delete",
            "deleted_uids": uids,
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
    push_undo(conn, "k_delete", f"删除 {len(uids)} 篇知识", undo_payload)
    result = {
        "status": "OK",
        "deleted": [str(row["k_slug"]) for _, row in selected],
        "k_uids": uids,
        "tombstones_written": written,
        "exclusive_revs": sorted(krev_names),
    }
    if pending is not None:
        result["_pending"] = pending
    else:
        result["_deferred"] = deferred
    return result


def cmd_k_delete(args) -> tuple[dict, int]:
    """`td k delete <expr> [--dry-run] [--yes]`（--yes 仅接受显式 k_slug 列表）。"""
    store, early = _read_command_common(args)
    if early is not None:
        return early
    with store.exclusive_lock():
        conn, _heal = ensure_store_healthy(store)
        assert_no_stuck_tombstone_pending(store)
        try:
            result = _k_delete_payload(store, conn, args)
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


def _k_merge_payload(store, conn, args) -> dict:
    src_slug = str(getattr(args, "src", "") or "")
    dst_slug = str(getattr(args, "dst", "") or "")
    for slug in (src_slug, dst_slug):
        if _KNOWLEDGE_SLUG_RE.fullmatch(slug) is None:
            raise InvalidInput(f"k_slug 非法: {slug!r}")
    if src_slug == dst_slug:
        raise InvalidInput("merge 源与目标不能相同")
    src_row = conn.execute(
        "SELECT * FROM knowledge_docs WHERE k_slug=?", (src_slug,)
    ).fetchone()
    dst_row = conn.execute(
        "SELECT * FROM knowledge_docs WHERE k_slug=?", (dst_slug,)
    ).fetchone()
    if src_row is None:
        raise ItemNotFoundError(f"知识不存在: {src_slug}")
    if dst_row is None:
        raise ItemNotFoundError(f"知识不存在: {dst_slug}")
    published, published_corrupt = read_published_oids(store)
    ledger = read_tombstone_ledger_strict(store)

    src_doc = _load_knowledge_md(store, src_row)
    dst_doc = _load_knowledge_md(store, dst_row)
    src_covered = _covered_oids_for_doc(src_doc)
    src_exported = published_corrupt or any(
        oid in published for oid in src_covered
    )

    rev_seq = max(int(dst_doc.rev_seq), int(src_doc.rev_seq)) + 1
    parent_oids = [str(dst_doc.head_rev_oid)]
    if str(src_doc.head_rev_oid) not in parent_oids:
        parent_oids.append(str(src_doc.head_rev_oid))
    ancestor_oids = list(
        dict.fromkeys(
            [
                *parent_oids,
                *_interleave_ordered(
                    [str(dst_doc.head_rev_oid), *dst_doc.ancestor_oids],
                    [str(src_doc.head_rev_oid), *src_doc.ancestor_oids],
                ),
            ]
        )
    )[:16]
    absorbed: list = []
    for uid in [
        *dst_doc.absorbed_uids, str(src_doc.k_uid), *src_doc.absorbed_uids,
    ]:
        text = str(uid)
        if text and text not in absorbed:
            absorbed.append(text)
    # 自指集必须在 `_finalize_knowledge_doc` 之前定格：此刻 `knowledge_absorbed`
    # 表尚未更新，纯 DB 闭包还看不到 src 及其吸收谱系。
    self_targets = sorted(
        {
            str(dst_doc.k_uid),
            *(str(uid) for uid in absorbed),
            *knowledge_target_uids(conn, str(dst_doc.k_uid)),
        }
    )
    target_set = set(self_targets)
    kept_relations = [
        relation
        for relation in dst_doc.relations
        if not _relation_resolves_into(conn, relation, target_set)
    ]
    marks = ",".join("?" * len(self_targets))
    transferred_companion = conn.execute(
        f"SELECT 1 FROM knowledge_edges WHERE rel_type='extends'"
        f" AND dst_k_uid IN ({marks}) AND src_k_uid NOT IN ({marks}) LIMIT 1",
        [*self_targets, *self_targets],
    ).fetchone()
    if transferred_companion is not None and _extends_targets_of(kept_relations):
        raise InvalidInput(
            "merge 会使目标同时持有外出 extends 与入向 extends 伴生"
            "（禁止 2 跳链）"
        )

    merged = KnowledgeDoc(
        schema_version=dst_doc.schema_version,
        k_uid=str(dst_doc.k_uid),
        k_slug=str(dst_doc.k_slug),
        rev_seq=rev_seq,
        title=str(dst_doc.title),
        domain=str(dst_doc.domain),
        aliases=list(dst_doc.aliases),
        summary=str(dst_doc.summary),
        valid_for=str(dst_doc.valid_for),
        parent_oids=parent_oids,
        ancestor_oids=ancestor_oids,
        absorbed_uids=absorbed,
        sec_last_rev={},
        updated_at=_utc_now(),
        last_actor=_normalize_actor(getattr(args, "actor", None)),
        last_model=_normalize_model(getattr(args, "model", None)),
        relations=list(kept_relations),
        origin_topics=list(dst_doc.origin_topics),
        sections=_clone_sections(dst_doc.sections),
        frontmatter_extra=dict(dst_doc.frontmatter_extra),
    )
    merged.sec_last_rev = {
        str(section.sec_id): dict(
            dst_doc.sec_last_rev.get(section.sec_id)
            or {"rev_oid": dst_doc.head_rev_oid, "rev_seq": dst_doc.rev_seq}
        )
        for section in merged.sections
    }
    normalized, md_text, krev_text, new_oid = _finalize_knowledge_doc(
        merged, dst_doc, rev_seq=rev_seq
    )

    dst_md_path = store.knowledge_dir / f"{dst_slug}.md"
    src_md_path = store.knowledge_dir / f"{src_slug}.md"
    old_dst_md = dst_md_path.read_text(encoding="utf-8")
    pre_files = {
        str(dst_md_path): old_dst_md,
        str(src_md_path): src_md_path.read_text(encoding="utf-8"),
    }
    created: list = []
    if src_exported:
        _snapshot_tombstone_ledger(store, pre_files, created)
    krev_path = store.k_revs_dir / krev_file_name(new_oid)
    created_krev = not krev_path.is_file()
    if created_krev:
        created.append(str(krev_path))
    krev_path.parent.mkdir(parents=True, exist_ok=True)
    old_dst_md_sha = file_sha256(dst_md_path)
    expected_ledger_sha = file_sha256(store.tombstones_path)

    written: list = []
    tombstone_oids: list = []
    if src_exported:
        entry = {
            "kind": "knowledge",
            "slug": src_slug,
            "deleted_at": _utc_now(),
            "max_rev_seq": int(src_doc.rev_seq),
            "last_rev_oid": str(src_doc.head_rev_oid),
            "covered_oids": src_covered,
            "absorbed_uids": [str(item) for item in src_doc.absorbed_uids],
            "merged_into_uid": str(dst_doc.k_uid),
        }
        ledger[str(src_doc.k_uid)] = _merge_tombstone_entry(
            ledger.get(str(src_doc.k_uid)), entry
        )
        written.append(src_slug)
        tombstone_oids.append(
            _tombstone_oid("knowledge", str(src_doc.k_uid), str(src_doc.head_rev_oid))
        )

    # 先落盘 v:2 journal（含 dst 恢复信息与双端指纹），再写 dst 文件——commit 可回滚
    pending = {
        "v": _TOMBSTONE_PENDING_VERSION,
        "op": "k_merge",
        "dst_k_uid": str(dst_doc.k_uid),
        "dst_slug": dst_slug,
        "new_rev_oid": new_oid,
        "old_dst_md_path": _pending_rel_path(store, dst_md_path),
        "old_dst_md": old_dst_md,
        "old_dst_md_sha": old_dst_md_sha,
        "new_dst_md_sha": sha256_text(md_text),
        "new_krev_path": _pending_rel_path(store, krev_path),
        "created_krev": created_krev,
        "new_krev_sha": sha256_text(krev_text),
        "deleted_uids": [str(src_doc.k_uid)],
        "ledger": ledger if src_exported else {},
        "deferred": [
            {
                "path": _pending_rel_path(store, src_md_path),
                "expected_sha": file_sha256(src_md_path),
            }
        ],
    }
    if src_exported:
        pending["expected_ledger_sha"] = expected_ledger_sha
        pending["target_ledger_sha"] = sha256_text(
            serialize_tombstones_ledger(ledger)
        )
    write_tombstone_pending(store, pending)

    atomic_write_text(krev_path, krev_text)
    atomic_write_text(dst_md_path, md_text)
    stat = dst_md_path.stat()
    upsert_knowledge_doc(
        conn, normalized, sha256_text(md_text), stat.st_mtime_ns, stat.st_size
    )
    plan_src = plan_k_cascade(conn, store, [str(src_doc.k_uid)])
    apply_k_cascade(conn, plan_src)
    if src_exported:
        upsert_tombstone_row(conn, str(src_doc.k_uid), ledger[str(src_doc.k_uid)])

    summary = str(getattr(args, "summary", "") or f"并入 {dst_slug}")
    undo_payload = {
        "pre_files": pre_files,
        "post_hashes": {str(dst_md_path): sha256_text(md_text)},
        "created": created,
        "new_krev_oid": new_oid,
        "merged_from": src_slug,
    }
    if tombstone_oids:
        undo_payload["tombstone_oids"] = tombstone_oids
    push_undo(conn, "k_merge", summary, undo_payload)
    return {
        "status": "OK",
        "src": src_slug,
        "dst": dst_slug,
        "dst_k_uid": str(dst_doc.k_uid),
        "rev_seq": rev_seq,
        "head_rev_oid": new_oid,
        "base_sha": sha256_text(md_text),
        "absorbed_uids": [str(item) for item in normalized.absorbed_uids],
        "src_exported": src_exported,
        "tombstones_written": written,
        "echo": (
            f"⚓ TopicDock-K: {dst_slug} "
            f"({new_oid[3:9]}@{sha256_text(md_text)[:6]})"
        ),
        "_pending": pending,
    }


def cmd_k_merge(args) -> tuple[dict, int]:
    """`td k merge <src_slug> <dst_slug> [--summary] [--actor] [--model]`。"""
    store, early = _read_command_common(args)
    if early is not None:
        return early
    record_spec: dict = {}
    with store.exclusive_lock():
        conn, _heal = ensure_store_healthy(store)
        assert_no_stuck_tombstone_pending(store)
        prior_dst = conn.execute(
            "SELECT head_rev_oid, md_sha256 FROM knowledge_docs WHERE k_slug=?",
            (str(getattr(args, "dst", "")),),
        ).fetchone()
        try:
            result = _k_merge_payload(store, conn, args)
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
        try:
            record_spec = _record_spec_from_k_merge(conn, result, prior_dst)
        except BaseException:
            record_spec = {}
    if record_spec:
        _record_session_watermark(store, **record_spec)
    return result, EXIT_OK


# ---------- td export（graph / bagit） ----------


def _collect_knowledge_export(store, conn, domain=None) -> list:
    sql = f"SELECT {_KNOWLEDGE_COLUMNS} FROM knowledge_docs"
    params: list = []
    if domain:
        sql += " WHERE domain=?"
        params.append(str(domain))
    sql += " ORDER BY k_slug"
    out: list = []
    for row in conn.execute(sql, params).fetchall():
        path = store.knowledge_dir / f"{row['k_slug']}.md"
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        try:
            doc = parse_knowledge_md(text)
        except (ValueError, TypeError):
            continue
        out.append({"row": row, "doc": doc, "text": text})
    return out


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


def _publish_exported_oids(store, knowledge, hop_entries, ledger) -> int:
    oids: list = []
    for item in knowledge:
        oid = str(item["doc"].head_rev_oid)
        if oid:
            oids.append(oid)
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


def _moc_mermaid(entries, edges) -> str:
    ids = {entry["k_uid"]: f"n{index}" for index, entry in enumerate(entries)}
    lines = ["```mermaid", "graph LR"]
    for entry in entries:
        lines.append(f'  {ids[entry["k_uid"]]}["{entry["k_slug"]}"]')
    for edge in edges:
        if edge["source"] in ids and edge["target"] in ids:
            lines.append(
                f'  {ids[edge["source"]]} -->|{edge["rel_type"]}| '
                f'{ids[edge["target"]]}'
            )
    lines.append("```")
    return "\n".join(lines)


def _export_graph_payload(store, conn, args, out: Path) -> dict:
    scope = str(getattr(args, "scope", None) or "all")
    domain = getattr(args, "domain", None)
    wikilinks = bool(getattr(args, "wikilinks", False))
    knowledge = (
        _collect_knowledge_export(store, conn, domain)
        if scope in ("all", "knowledge") else []
    )
    topic_entries, hop_entries = (
        _collect_topic_export(store, conn) if scope in ("all", "topic") else ([], [])
    )

    files: dict = {}
    for item in knowledge:
        files[f"knowledge/{item['doc'].k_slug}.md"] = item["text"]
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
    edges: list = []
    by_domain: dict = {}
    for item in knowledge:
        doc = item["doc"]
        nodes.append({
            "id": str(doc.k_uid), "kind": "knowledge", "slug": str(doc.k_slug),
            "title": str(doc.title), "domain": str(doc.domain),
        })
        by_domain.setdefault(str(doc.domain), []).append(doc)
        for relation in doc.relations:
            edges.append({
                "source": str(doc.k_uid),
                "target": str(relation.get("target_uid", "")),
                "rel_type": str(relation.get("type", "")),
            })
    for topic_id, _text in topic_entries:
        nodes.append({"id": topic_id, "kind": "topic", "slug": topic_id})
    files["graph.json"] = json.dumps(
        {"nodes": nodes, "edges": edges}, ensure_ascii=False, indent=2
    ) + "\n"

    for domain_name, docs in by_domain.items():
        entries = [
            {
                "k_uid": str(doc.k_uid), "k_slug": str(doc.k_slug),
                "title": str(doc.title), "summary": str(doc.summary),
            }
            for doc in docs
        ]
        lines = [f"# {domain_name} 知识地图 (MOC)", ""]
        for entry in entries:
            link = (
                f"[[{entry['k_slug']}]]" if wikilinks
                else f"[{entry['title']}](knowledge/{entry['k_slug']}.md)"
            )
            lines.append(f"- {link} — {entry['summary']}")
        lines.append("")
        lines.append(_moc_mermaid(entries, edges))
        files[f"_MOC-{domain_name}.md"] = "\n".join(lines) + "\n"
        files[f"mermaid/{domain_name}.mmd"] = _moc_mermaid(entries, edges) + "\n"

    files["manifest-sha256.txt"] = _graph_manifest(files)
    _write_export_files(out, files)
    return {
        "status": "OK", "format": "graph", "out": str(out), "scope": scope,
        "knowledge": len(knowledge), "topics": len(topic_entries),
        "hops": len(hop_entries), "graph": True,
    }


def _export_bagit_payload(store, conn, args, out: Path) -> dict:
    scope = str(getattr(args, "scope", None) or "all")
    domain = getattr(args, "domain", None)
    knowledge = (
        _collect_knowledge_export(store, conn, domain)
        if scope in ("all", "knowledge") else []
    )
    topic_entries, hop_entries = (
        _collect_topic_export(store, conn) if scope in ("all", "topic") else ([], [])
    )
    ledger = read_tombstone_ledger_strict(store)

    payload_files: dict = {}
    for item in knowledge:
        payload_files[f"knowledge/{item['doc'].k_slug}.md"] = item["text"]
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

    sealed = _publish_exported_oids(store, knowledge, hop_entries, ledger)
    return {
        "status": "OK", "format": "bagit", "out": str(out), "scope": scope,
        "knowledge": len(knowledge), "topics": len(topic_entries),
        "hops": len(hop_entries), "sealed_oids": sealed, "graph": False,
    }


def _export_payload(store, conn, args) -> dict:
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
    """`td export --out <dir> [--scope] [--domain] [--format graph|bagit] [--wikilinks]`。"""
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


# ---------- td import（manifest 校验 → A 墓碑合并传播 → B 过滤 → C 合流） ----------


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


def _read_import_knowledge(root: Path, verified: set) -> list:
    directory = root / "knowledge"
    if not directory.is_dir():
        return []
    out: list = []
    for path in sorted(directory.glob("*.md")):
        if path.resolve() not in verified:
            continue
        try:
            text = path.read_text(encoding="utf-8")
            doc = parse_knowledge_md(text)
        except (OSError, ValueError, TypeError):
            continue
        if compute_krev_oid(doc) != str(doc.head_rev_oid):
            continue
        out.append(doc)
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


def _union_relations(left, right) -> list:
    out: list = []
    seen: set = set()
    for relation in [*left, *right]:
        key = (str(relation.get("type", "")), str(relation.get("target_uid", "")))
        if key in seen:
            continue
        seen.add(key)
        out.append(dict(relation))
    return out


def _union_origins(left, right) -> list:
    out: list = []
    seen: set = set()
    for origin in [*left, *right]:
        key = str(origin.get("topic_uid", "")) or str(origin.get("topic_id", ""))
        if key in seen:
            continue
        seen.add(key)
        out.append(dict(origin))
    return out


def _append_review_note(section) -> KnowledgeSection:
    note = "--- [并发修订待合流] ---\n（另一侧已删除本节的并发修订已保留，请人工复核）"
    body = section.body + ("\n" if section.body else "") + note
    return KnowledgeSection(
        sec_id=str(section.sec_id),
        title=str(section.title),
        role=str(section.role),
        insight=str(section.insight),
        body=body,
        examples=[dict(example) for example in section.examples],
    )


def _fold_section_examples(section) -> str:
    lines = []
    for example in section.examples:
        lines.append(
            "典型例证 (并入): "
            f"{example.get('title', '')} — {example.get('scenario', '')} / "
            f"{example.get('takeaway', '')}"
        )
    return "\n".join(lines)


def _merge_imported_doc(loc, inc):
    """并发分叉文档/章节级确定性合流（N5/N5a/N5b）。返回 (doc, md_text)。"""
    def order_key(doc):
        return (int(doc.rev_seq), str(doc.updated_at), str(doc.head_rev_oid))

    winner, loser = (loc, inc) if order_key(loc) >= order_key(inc) else (inc, loc)
    merge_rev_seq = max(int(loc.rev_seq), int(inc.rev_seq)) + 1
    parent_oids = [str(loc.head_rev_oid), str(inc.head_rev_oid)]
    ancestor_oids = list(
        dict.fromkeys(
            [
                *parent_oids,
                *_interleave_ordered(
                    [str(winner.head_rev_oid), *winner.ancestor_oids],
                    [str(loser.head_rev_oid), *loser.ancestor_oids],
                ),
            ]
        )
    )[:16]
    aliases: list = []
    for alias in [*winner.aliases, *loser.aliases]:
        if alias not in aliases:
            aliases.append(alias)
    aliases = aliases[:6]
    absorbed: list = []
    for uid in [*winner.absorbed_uids, *loser.absorbed_uids]:
        if uid not in absorbed:
            absorbed.append(uid)

    loc_by = {section.sec_id: section for section in loc.sections}
    inc_by = {section.sec_id: section for section in inc.sections}
    loc_anc = set(loc.ancestor_oids) | set(loc.parent_oids) | {loc.head_rev_oid}
    inc_anc = set(inc.ancestor_oids) | set(inc.parent_oids) | {inc.head_rev_oid}
    order = list(
        dict.fromkeys(
            [section.sec_id for section in loc.sections]
            + [section.sec_id for section in inc.sections]
        )
    )

    sections: list = []
    sec_revs: dict = {}
    conflicts: set = set()

    def loc_sec_rev(sec_id):
        return str((loc.sec_last_rev.get(sec_id) or {}).get("rev_oid", ""))

    def inc_sec_rev(sec_id):
        return str((inc.sec_last_rev.get(sec_id) or {}).get("rev_oid", ""))

    def section_key(doc, sec_id):
        """N5a 章节级胜负键：sec_last_rev.rev_seq → updated_at → rev_oid。"""
        entry = doc.sec_last_rev.get(sec_id) or {}
        try:
            seq = int(entry.get("rev_seq", doc.rev_seq) or doc.rev_seq)
        except (TypeError, ValueError):
            seq = int(doc.rev_seq)
        return (
            seq,
            str(doc.updated_at),
            str(entry.get("rev_oid", "")),
            str(doc.head_rev_oid),
        )

    for sec_id in order:
        loc_sec = loc_by.get(sec_id)
        inc_sec = inc_by.get(sec_id)
        if loc_sec is not None and inc_sec is not None:
            l_rev, i_rev = loc_sec_rev(sec_id), inc_sec_rev(sec_id)
            if l_rev == i_rev:
                sections.append(loc_sec)
                sec_revs[sec_id] = dict(
                    loc.sec_last_rev.get(sec_id)
                    or {"rev_oid": l_rev, "rev_seq": int(loc.rev_seq)}
                )
            elif l_rev and l_rev in inc_anc:
                sections.append(inc_sec)
                sec_revs[sec_id] = dict(
                    inc.sec_last_rev.get(sec_id)
                    or {"rev_oid": i_rev, "rev_seq": int(inc.rev_seq)}
                )
            elif i_rev and i_rev in loc_anc:
                sections.append(loc_sec)
                sec_revs[sec_id] = dict(
                    loc.sec_last_rev.get(sec_id)
                    or {"rev_oid": l_rev, "rev_seq": int(loc.rev_seq)}
                )
            else:
                w_sec, l_sec = (
                    (loc_sec, inc_sec)
                    if section_key(loc, sec_id) >= section_key(inc, sec_id)
                    else (inc_sec, loc_sec)
                )
                extra = [l_sec.body] if l_sec.body else []
                for example in l_sec.examples:
                    extra.append(
                        "典型例证 (并发并入): "
                        f"{example.get('title', '')} — "
                        f"{example.get('scenario', '')} / "
                        f"{example.get('takeaway', '')}"
                    )
                body = w_sec.body
                if extra:
                    body = body + "\n--- [并发修订待合流] ---\n" + "\n".join(extra)
                sections.append(
                    KnowledgeSection(
                        sec_id=str(w_sec.sec_id),
                        title=str(w_sec.title),
                        role=str(w_sec.role),
                        insight=str(w_sec.insight),
                        body=body,
                        examples=[dict(example) for example in w_sec.examples],
                    )
                )
                conflicts.add(sec_id)
        elif inc_sec is None:
            l_rev = loc_sec_rev(sec_id)
            if l_rev and l_rev in inc_anc:
                continue  # 对端已见该节修订后删除 → 采纳删除
            if str(inc.head_rev_oid) in loc_anc:
                # 本地是对端的后代：对端从未拥有该节 → 单侧新增，保留且不附冲突注记
                sections.append(loc_sec)
                sec_revs[sec_id] = dict(
                    loc.sec_last_rev.get(sec_id)
                    or {"rev_oid": l_rev, "rev_seq": int(loc.rev_seq)}
                )
            else:
                sections.append(_append_review_note(loc_sec))
                conflicts.add(sec_id)
        else:  # loc_sec is None
            i_rev = inc_sec_rev(sec_id)
            if i_rev and i_rev in loc_anc:
                continue  # 本地已见该节修订后删除 → 采纳删除
            if str(loc.head_rev_oid) in inc_anc:
                sections.append(inc_sec)
                sec_revs[sec_id] = dict(
                    inc.sec_last_rev.get(sec_id)
                    or {"rev_oid": i_rev, "rev_seq": int(inc.rev_seq)}
                )
            else:
                sections.append(_append_review_note(inc_sec))
                conflicts.add(sec_id)

    if len(sections) > 8:
        keep = sections[:8]
        overflow = sections[8:]
        tail_lines: list = []
        for section in overflow:
            tail_lines.append("")
            tail_lines.append(f"## {section.title} (并入)")
            if section.body:
                tail_lines.append(section.body)
            extra = _fold_section_examples(section)
            if extra:
                tail_lines.append(extra)
        last = keep[7]
        keep[7] = KnowledgeSection(
            sec_id=str(last.sec_id),
            title=str(last.title),
            role=str(last.role),
            insight=str(last.insight),
            body=last.body + "\n" + "\n".join(tail_lines),
            examples=[dict(example) for example in last.examples],
        )
        sections = keep
        # N5b：第 8 节承载折叠内容后必须标记为本次合流修订，否则其旧 rev 会被
        # 后代分支误判为祖先并整节替换，导致折叠内容静默丢失。
        conflicts.add(str(keep[7].sec_id))

    doc = KnowledgeDoc(
        schema_version=winner.schema_version,
        k_uid=str(loc.k_uid),
        k_slug=str(loc.k_slug),
        rev_seq=merge_rev_seq,
        title=str(winner.title),
        domain=str(winner.domain),
        aliases=aliases,
        summary=str(winner.summary),
        valid_for=str(winner.valid_for),
        parent_oids=parent_oids,
        ancestor_oids=ancestor_oids,
        absorbed_uids=absorbed,
        sec_last_rev={},
        updated_at=_utc_now(),
        last_actor=str(winner.last_actor),
        last_model=str(winner.last_model),
        relations=_union_relations(winner.relations, loser.relations),
        origin_topics=_union_origins(winner.origin_topics, loser.origin_topics),
        sections=sections,
        frontmatter_extra=dict(winner.frontmatter_extra),
    )
    for section in doc.sections:
        if section.sec_id in conflicts or section.sec_id not in sec_revs:
            doc.sec_last_rev[section.sec_id] = {
                "rev_oid": "", "rev_seq": merge_rev_seq,
            }
        else:
            doc.sec_last_rev[section.sec_id] = sec_revs[section.sec_id]
    validate_knowledge_doc(doc)
    oid = compute_krev_oid(doc)
    doc.head_rev_oid = oid
    for sec_id in conflicts:
        if sec_id in doc.sec_last_rev:
            doc.sec_last_rev[sec_id] = {"rev_oid": oid, "rev_seq": merge_rev_seq}
    normalized = parse_knowledge_md(render_knowledge_md(doc))
    if str(normalized.head_rev_oid) != oid:
        raise InvalidInput("导入合流 17 键回合恒等校验失败")
    return normalized, render_knowledge_md(normalized)


def _unique_k_slug(conn, slug: str, k_uid: str) -> str:
    """撞名消歧：`<slug>-<uid[:6]>`（必要时加长），保证 ≤64 且全局唯一。"""
    base = re.sub(r"[^a-z0-9-]", "-", str(slug)).strip("-") or "knowledge"
    if conn.execute(
        "SELECT 1 FROM knowledge_docs WHERE k_slug=?", (base,)
    ).fetchone() is None:
        return base
    row = conn.execute(
        "SELECT k_uid FROM knowledge_docs WHERE k_slug=?", (base,)
    ).fetchone()
    if row is not None and str(row["k_uid"]) == str(k_uid):
        return base
    for length in (6, 8, 10, 12, 16):
        candidate = f"{base[: 63 - length - 1]}-{str(k_uid)[:length]}"
        row = conn.execute(
            "SELECT k_uid FROM knowledge_docs WHERE k_slug=?", (candidate,)
        ).fetchone()
        if row is None or str(row["k_uid"]) == str(k_uid):
            return candidate
    return f"{base[:40]}-{str(k_uid)[:16]}"


def _with_slug(doc, new_slug: str):
    if str(doc.k_slug) == new_slug:
        return doc, render_knowledge_md(doc)
    clone = KnowledgeDoc(
        schema_version=doc.schema_version, k_uid=str(doc.k_uid),
        k_slug=new_slug, rev_seq=int(doc.rev_seq), title=str(doc.title),
        domain=str(doc.domain), aliases=list(doc.aliases),
        summary=str(doc.summary), valid_for=str(doc.valid_for),
        parent_oids=list(doc.parent_oids), ancestor_oids=list(doc.ancestor_oids),
        absorbed_uids=list(doc.absorbed_uids), sec_last_rev=dict(doc.sec_last_rev),
        updated_at=str(doc.updated_at), last_actor=str(doc.last_actor),
        last_model=str(doc.last_model), relations=list(doc.relations),
        origin_topics=list(doc.origin_topics),
        sections=_clone_sections(doc.sections),
        frontmatter_extra=dict(doc.frontmatter_extra),
    )
    clone.head_rev_oid = str(doc.head_rev_oid)
    return clone, render_knowledge_md(clone)


def _write_imported_doc(store, conn, doc, md_text: str) -> None:
    path = store.knowledge_dir / f"{doc.k_slug}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, md_text)
    stat = path.stat()
    upsert_knowledge_doc(
        conn, doc, sha256_text(md_text), stat.st_mtime_ns, stat.st_size
    )


def _write_quarantine_copy(store, doc, md_text: str, reports: list) -> str:
    """冲突安全的传入隔离稿写入：唯一名 + 不覆盖既有 `.corrupt`，I/O 失败关闭。"""
    base = f"{doc.k_slug}-{str(doc.k_uid)[:8]}"
    target = store.knowledge_dir / f"{base}.md.corrupt"
    counter = 1
    while target.exists():
        target = store.knowledge_dir / f"{base}-{counter}.md.corrupt"
        counter += 1
    store.ensure_gitignore()
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        atomic_write_text(target, md_text)
    except OSError as exc:
        raise InvalidInput(f"隔离稿写入失败（失败关闭）: {target.name}: {exc}")
    reports.append(
        {
            "name": "knowledge_quarantined",
            "status": "quarantined",
            "detail": f"{doc.k_slug} -> {target.name}（导入墓碑拦截）",
        }
    )
    return target.name


def _build_propagation_plan(store, conn, ledger: dict) -> list:
    """步骤 A 计划：合并后墓碑覆盖的本地存活知识/Topic 的确定性传播清单。"""
    plan: list = []
    for row in conn.execute(
        "SELECT k_uid, k_slug FROM knowledge_docs"
    ).fetchall():
        uid = str(row["k_uid"])
        slug = str(row["k_slug"])
        entry = ledger.get(uid)
        if not isinstance(entry, dict):
            continue
        doc = _load_knowledge_doc(store, slug)
        if doc is None:
            continue
        if not _tombstone_covers_knowledge(entry, doc):
            continue
        action = (
            "unlink"
            if doc.head_rev_oid == str(entry.get("last_rev_oid", ""))
            else "quarantine"
        )
        md_path = store.knowledge_dir / f"{slug}.md"
        plan.append(
            {
                "kind": "knowledge", "uid": uid, "slug": slug, "action": action,
                "md_path": _pending_rel_path(store, md_path),
                "expected_md_sha": file_sha256(md_path),
            }
        )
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


def _cleanup_stale_uid_md(store, conn, doc, keep_slug: str) -> None:
    """清理同一 k_uid 因历史误导入遗留的旧 slug `.md`（仅当无 DB 行且 uid 相同）。"""
    if str(doc.k_slug) == keep_slug:
        return
    stale = store.knowledge_dir / f"{doc.k_slug}.md"
    if not stale.is_file():
        return
    if conn.execute(
        "SELECT 1 FROM knowledge_docs WHERE k_slug=?", (str(doc.k_slug),)
    ).fetchone() is not None:
        return
    try:
        stale_doc = parse_knowledge_md(stale.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return
    if str(stale_doc.k_uid) != str(doc.k_uid):
        return
    try:
        stale.unlink()
    except OSError as exc:
        raise InvalidInput(
            f"旧同名知识文件清理失败（失败关闭）: {stale.name}: {exc}"
        )


def _import_same_uid(store, conn, doc, local_row, imported, fast_forwarded,
                     merged, skipped) -> None:
    """同 k_uid 合流：先用 UID 命中本地行，再按 ancestry 决定 fast-forward/合流。"""
    local_slug = str(local_row["k_slug"])
    _cleanup_stale_uid_md(store, conn, doc, local_slug)
    local_doc = _load_knowledge_doc(store, local_slug)
    if local_doc is None:
        renamed, md_text = _with_slug(doc, local_slug)
        _write_imported_doc(store, conn, renamed, md_text)
        fast_forwarded.append(local_slug)
        return
    if (
        str(doc.head_rev_oid) == str(local_doc.head_rev_oid)
        or str(doc.head_rev_oid) in set(local_doc.ancestor_oids)
    ):
        skipped.append(local_slug)
        return
    if str(local_doc.head_rev_oid) in set(doc.ancestor_oids):
        renamed, md_text = _with_slug(doc, local_slug)
        _write_imported_doc(store, conn, renamed, md_text)
        fast_forwarded.append(local_slug)
        return
    merged_doc, md_text = _merge_imported_doc(local_doc, doc)
    _write_imported_doc(store, conn, merged_doc, md_text)
    merged.append(str(merged_doc.k_slug))


def _import_knowledge_step(store, conn, incoming, ledger, reports) -> dict:
    """步骤 B（墓碑拦截）+ 步骤 C（撞名消歧与确定性合流，UID 优先）。"""
    imported: list = []
    fast_forwarded: list = []
    merged: list = []
    skipped: list = []
    blocked: list = []
    for doc in incoming:
        entry = ledger.get(str(doc.k_uid))
        if isinstance(entry, dict) and _tombstone_covers_knowledge(entry, doc):
            head = str(doc.head_rev_oid)
            covered = {str(oid) for oid in (entry.get("covered_oids") or [])}
            if head in covered:
                skipped.append(str(doc.k_slug))
            else:
                _write_quarantine_copy(
                    store, doc, render_knowledge_md(doc), reports
                )
                blocked.append(str(doc.k_slug))
            continue
        uid_row = conn.execute(
            "SELECT * FROM knowledge_docs WHERE k_uid=?", (str(doc.k_uid),)
        ).fetchone()
        if uid_row is not None:
            _import_same_uid(
                store, conn, doc, uid_row,
                imported, fast_forwarded, merged, skipped,
            )
            continue
        slug_row = conn.execute(
            "SELECT * FROM knowledge_docs WHERE k_slug=?", (str(doc.k_slug),)
        ).fetchone()
        if slug_row is not None:
            new_slug = _unique_k_slug(conn, doc.k_slug, doc.k_uid)
            renamed, md_text = _with_slug(doc, new_slug)
            _write_imported_doc(store, conn, renamed, md_text)
            imported.append(new_slug)
            continue
        new_slug = _unique_k_slug(conn, doc.k_slug, doc.k_uid)
        renamed, md_text = _with_slug(doc, new_slug)
        _write_imported_doc(store, conn, renamed, md_text)
        imported.append(new_slug)
    return {
        "imported": imported, "fast_forwarded": fast_forwarded,
        "merged": merged, "skipped": skipped, "blocked_by_tombstone": blocked,
    }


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
    incoming_docs = _read_import_knowledge(root, verified)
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
            "incoming_knowledge": [str(doc.k_slug) for doc in incoming_docs],
            "incoming_topics": [topic_id for topic_id, _t, _h in incoming_topics],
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
    for uid, entry in merged_ledger.items():
        upsert_tombstone_row(conn, uid, entry)

    quarantine_reports: list = []
    (
        deleted_locally,
        quarantined_locally,
        local_blocked,
        local_reports,
    ) = execute_propagation_plan(store, conn, propagation_plan)
    quarantine_reports.extend(local_reports)
    # 步骤 A 已删除的本地行此刻仍在旧 DB 快照中；步骤 B 先按 ledger 拦截传入实体，
    # 因而不存在“已删本地文档被同批传入文件重新写回”的窗口。
    result = _import_knowledge_step(
        store, conn, incoming_docs, merged_ledger, quarantine_reports
    )
    blocked_by_tombstone = list(
        dict.fromkeys(
            [*local_blocked, *result.get("blocked_by_tombstone", [])]
        )
    )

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

    result.update({
        "status": "OK", "from": str(base_dir), "dry_run": False,
        "manifest_verified": manifest_verified,
        "tombstones_merged": len(merged_ledger),
        "deleted_locally": deleted_locally,
        "quarantined_locally": quarantined_locally,
        "blocked_by_tombstone": blocked_by_tombstone,
        "quarantine_reports": quarantine_reports,
        "topics_imported": topics_imported,
        "topics_skipped": topics_skipped,
    })
    return result


def cmd_import(args) -> tuple[dict, int]:
    """`td import --from <dir> [--dry-run]`：校验 → 墓碑合并传播 → 过滤 → 确定性合流。"""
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
