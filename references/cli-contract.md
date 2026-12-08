# TopicDock CLI Contract Quick Reference (14 top-level subcommands + 7 `td k` subcommands + payload schema + output contract + exit codes)

Command form: `td <subcommand> ...` (`td` = the single-file engine `scripts/topicdock.py`; Python >= 3.9, standard library only).
Global options `--json` / `--store-dir <dir>` / `--workspace <dir>` may appear before or after the subcommand: `--json` prints indented JSON (human-readable mode prints multi-line key-value text — see the "Human-readable rendering" contract in §3); `--store-dir` sets the store directory explicitly; `--workspace` overrides the address-resolution start point (default cwd, bubbling up to the global `~/.topicdock/` — see the bootstrap section in `SKILL.md`).

Syntax authority: `references/markdown-spec.md` (this file does not repeat the dual-template syntax).

---

## 1. The top-level subcommands (14)

| Subcommand | Signature | Core behavior & self-heal guarantees |
|---|---|---|
| `td init` | `--scope global\|local [--path <dir>]` | Initializes `<store_dir>` (`.gitignore` incl. the `.topicdock-published.json` / `.topicdock-tombstone-pending.json` / `*.corrupt` lines + `.topicdock-meta.json`; creates `topics/`, `hops/`, `knowledge/`, `k_revs/`, `tombstones/`; the DB is created lazily); with `--path` it additionally writes the pointer config (global → `~/.agents/topicdock/config.json`, local → `<cwd>/.agents/topicdock.json`, content `{"store_dir":"<abs>"}`); idempotent, returns the current state |
| `td use` | `[<topic_id\|index>] [--trace <auto\|items>] [--knowledge <outline\|full\|none\|k_slug[:sec_id],...>]` | Explicit selector (pure digits = 1-based index in the same order as `list`, otherwise a topic_id) → returns the md full text + `(head_hop, base_sha full 64 hex)` + three-state artifact probing + **fixed `bound_knowledge`** (`probe_knowledge_refs` states, `[]` when unbound); optional `--trace` (takes a required value when present and may be omitted entirely — a single-value option with no `nargs="?"`, eliminating argparse ambiguity with the optional positional `topic`): `auto` inlines the full historical evidence blocks of all currently unresolved `[Q]` and `[~]`-state `[A]` items in the same call (`"traces": {"Q1": {...}, ...}`); a comma-separated id list (e.g. `C3,C4,Q3`) inlines the specified items' history blocks (a missing explicit item sets `"traces"[id]` to `{"missing_item": true}` without interrupting the mount); the no-selector list/empty-store branches ignore `--trace`. `--knowledge` inlines bound knowledge in the same response: `outline` → per-ref base row + `outline` (0 opens of section bodies), `full` → full tutorial bodies in binding order, `none`/absent → no `knowledge` key; otherwise a comma list of `k_slug[:sec_id]` picks (unknown slug → `TOPIC_NOT_FOUND` exit 5; unknown `sec_id` → `INVALID_INPUT` exit 7); output field `knowledge` = the inlined entries |
| `td match` | `[--topic <kw> [--topic <kw2> ...]] [--tier all\|partial\|any] [--scope all\|topic\|knowledge] [--recent] [--trace <auto\|items>]` | Call after the primary LLM decomposes keywords (one keyword per concept — multiple keywords AND-narrow: a topic matching every query token lands in the `all` tier, matching ≥ ⌈|T|/2⌉ tokens in `partial`, matching any token in `any`); tiered recall with an in-tier relative bm25 score of 0-100 (`round(1 + 99*(worst-bm25)/(worst-best))`, degenerate buckets all 100; ties by `updated_at` DESC, then `topic_id` ASC); `--tier` is a cumulative recall floor — `all` = the all tier only (**default**), `partial` = all+partial with all first, `any` = all three layers; the `recall` summary is computed over all three layers (`any_term` is the union count of all tiers, not the any-tier count); the top <=5 hits (`full: true`) return `text` plus **`head_hop`, full 64-hex `base_sha`, and `artifacts`** (from the 6th item on, `full: false` without these fields), and with `--trace <auto\|items>` they additionally carry `"traces"`; match **locates only** — its `text` field is never mount evidence; the formal mount is always completed by `td use <id>`. Column scope (`--scope`), `--recent`, FTS degradation, and human-mode rendering: see the notes below the table |

**`td match` column scope, `--recent`, degradation, and human rendering** (details kept out of the table row above):

- `--scope` (default `all`): `topic` = topic column only; `knowledge` = knowledge column only (output shape = `td k match`); `all` = both columns (`results` + Top≤5 `knowledge` cards). Single-side degradation: with `--scope all` and the knowledge FTS unavailable the response still succeeds with `"knowledge": []` + `"knowledge_unavailable": true`; with `--scope knowledge` it fails closed (`MatchIndexUnavailable`, exit 1).
- `--recent` skips scoring and takes the <=5 most recent topics without `--topic` (same ordering as `list`/`use`; entries carry `score: null` with no `tier`/`matched_terms`, and the payload has no `recall`/`hint`); `--recent` + `--scope knowledge` → `INVALID_INPUT` exit 7.
- Input guards: empty-token queries and >500 query tokens → `INVALID_INPUT` (exit code 7); `--recent` together with `--tier` → `INVALID_INPUT` (exit code 7); a `--threshold` flag fails with an argparse usage error (exit code 2); FTS5 unavailable → `ERROR` (exit code 1; the message contains「td match 需要 SQLite 启用 FTS5；当前平台 <sys.platform> / SQLite <version>」— the emitted line carries a `MatchIndexUnavailable: ` prefix, and the message is optionally suffixed with「（<detail>）」).
- **Human-readable mode renders each hit as its own block** (never one collapsed JSON line): separator line → metadata key/value lines in the order `topic_id`/`title`/`tier`/`matched_terms`/`score`/`head_hop`/`full`/`updated_at` → the full 64-hex `base_sha` on its own line → `artifacts` line by line → the decoded `text` md line by line → end line; `full: false` hits emit the metadata block only (no `text`). See §3 for the shared folding rule.
| `td save` | `--stdin \| --json-file <path> [--amend] [--fork-as <new_id>] [--force-merge]` | The only authoritative Topic write entry: `(base_hop, base_sha)` two-factor CAS + exclusive lock + four-step commit (hop shard → md commit point → DB transaction + undo push); validates the optional `model` type; all 6 hop-writing paths route through `_finalize_hop_merkle_header` to write `topic_uid / parent_oids / origin_oids / hop_oid`; when the head's authoritative `compute_hop_oid` is absent from the `.topicdock-published.json` seal ledger (and the ledger is not corrupt), `--amend` merges in place when a non-empty `session_id` matches, `live_refs(head_hop) == 1`, the head chain has no missing ancestor, and the normalized `actor` subject has not changed (an empty `actor` never counts as a change); otherwise it auto-degrades to a new next hop (`degraded` flagged in the output) — including a sealed head or a corrupt ledger; when the in-place head's `actor` is empty and the payload `actor` is non-empty, the head's `actor` is backfilled. **Joint knowledge distillation**: the payload may add `knowledge_refs` / `refresh_knowledge_refs` / `knowledge_mutations` (see §2); every `knowledge_mutations` entry is a full `td k save` payload and is written in the same hop transaction; a plain save with no knowledge payload still re-derives the topic's `topic_knowledge_refs` rows from the new head hop (including automatic `deleted` dead-reference pruning) |
| `td merge` | `<src_topic_id> <dst_topic_id> [--summary "..."] [--session-id <id>] [--actor <name>] [--model <id>] [--next-focus "..."]` | Merges src's live items into dst, renumbered per dst's `next_seq` (`op=inherit, origin=src:item@hop` — trace stays unbroken); generates a dual-parent consolidation hop `[H_dst, H_src]` (inherits dst's `topic_uid`; both parents' `parent_oids`; `--actor` and `--model` default to `""` and do not inherit either parent's `model`); the two parents' `knowledge_refs` are unioned per `k_uid` order-preservingly and rewritten into dst's `topic_knowledge_refs` rows (src's rows are deleted in the same transaction); deletes `src.md` (its shards survive via the consolidation hop's references); undo push |
| `td trace` | `<topic_id> <item_id> [<extra_items> ...]` | Single- and multi-item lineage: positional `nargs="+"`, each element also accepts comma splitting (e.g. `C3,C4,Q3`), order-preserving dedupe, one exclusive lock and one in-memory `hop_cache`; **1 parsed item → the single-item structure**; >=2 items → any missing item reports `ITEM_NOT_FOUND` (exit code 5), all present → `{"status": "OK", "topic_id": ..., "item_ids": [...], "items": {...}}` (top-level `blocks` are not duplicated); internally walks `item_hops` in order + `item_links` cross-topic recursion (cycle-guarded) + overturn destination blocks + trailing destination notes; overturned/resolved/folded/consolidated items remain 100% traceable; missing hops are annotated `missing` |
| `td list` | `[--page P] [--page-size 10] [--all] [--filter "<kw>"]` | `updated_at` DESC, 10 per page, continuous global numbering across pages (page 2 = 11-20); `--filter` is a case-insensitive substring match on topic_id/title |
| `td view` | `<topic_id\|index> [--history] [--knowledge] [--hop <H_id>]` | Purely read-only. Without `--history`: returns the md full text + fixed `artifacts` (three-state probing of the `## 3.` links) + fixed `bound_knowledge` (`probe_knowledge_refs` states); `--knowledge` additionally inlines `knowledge` = full tutorial bodies of the live bindings in binding order. `--history` outputs the hop summary chain along the topic's first-parent own chain (`topic_origin == topic_id`) in reverse-chronological order (head first; attaches `model` when the hop header has a non-empty `str` `model`); broken links output the reachable part + `missing`/chain-break annotations. `--hop <H_id>` (must match `H\d+`) renders one single hop instead of the whole text: strict own-chain lineage validation (`topic_origin == topic_id` inside the fork boundary) then the hop header fields (`hop_id/topic_origin/title/created_at/actor/summary/next_focus`, plus `model` when non-empty) + all blocks `blocks[{item_id,op,text}]`; a foreign/ancestor-fork hop → `INVALID_INPUT` (exit code 7); combinable with `--history` (the payload additionally carries `history[]`) |
| `td delete` | `<expr> [--dry-run] [--yes]` | Preview (default / `--dry-run`): index expressions `2,4~6`, `keep 1,3` resolve to a topic_id list + exclusive hop counts + missing hop counts; execution `--yes` **accepts only an explicit topic_id list** (immune to concurrent re-ordering); physically deletes only exclusive shards with `live_refs == 0`; topics whose hops appear in the seal ledger (or, while the seal ledger is corrupt, conservatively treated as possibly exported — except a topic whose reachable hop chain is empty) are additionally recorded as `kind: "topic"` tombstones in `tombstones/index.json` before the commit via a `v: 2` journal (see §8), and the undo entry carries `tombstone_oids` (undo on them is always `UNDO_BLOCKED`) |
| `td undo` | `[--force]` | Pops the `undo_stack` top (LIMIT 3): post_hashes verification (`--force` relaxes only this layer) + "no new live child-hop references" always enforced + **seal check always enforced — a hop/revision sealed in `.topicdock-published.json`, or any `tombstone_oids` / `new_krev_oid` carried by the entry, or a corrupt ledger → `UNDO_BLOCKED`, exit code 7, `--force` cannot bypass** → journal atomic write → idempotent absolute restore (restore pre_files / delete newly created / per-topic high-watermark bump / full-store recompute; knowledge and krev files restore through the same `pre_files`/`created` mechanism, rolling both dimensions back in one step) → journal deleted |
| `td export` | `--out <dir> [--scope all\|knowledge\|topic] [--domain <d>] [--format graph\|bagit] [--wikilinks]` | Export a portable package into an empty directory (non-empty/not-a-directory → `INVALID_INPUT` exit 7). `graph` (default): `knowledge/<slug>.md`, `topics/<id>.md`, `hops/*.md`, `tombstones/index.json` (omitted when the ledger is empty), `graph.json` (nodes/edges), per-domain `_MOC-<domain>.md` + `mermaid/<domain>.mmd`, `manifest-sha256.txt`; does not touch the seal ledger. `bagit`: RFC 8493 bag (`bagit.txt`/`bag-info.txt`/`manifest-sha256.txt`/`tagmanifest-sha256.txt` + `data/` payload incl. `tombstones/index.json`) and seals the exported oids (`knowledge` head_rev_oids, `compute_hop_oid` of every exported hop, tombstone oids) into `.topicdock-published.json`; the ledger is read strictly — a corrupt ledger fails closed (`INVALID_INPUT` exit 7) |
| `td import` | `--from <dir> [--dry-run]` | Import a bagit package: manifest verification (missing manifest, illegal digest/line, unlisted payload files → `INVALID_INPUT` exit 7) → tombstone ledger merge (`_merge_tombstone_entry`) → step A: local tombstone propagation (knowledge docs covered by the merged ledger are unlinked when the head matches or quarantined otherwise; tombstoned topics are cascade-deleted; a non-empty propagation plan is journaled as a `v: 2` `import_propagate` log — all topic `.md` and `dead_hops` fingerprints pre-checked before any file action — and the DB is cold-rebuilt before the journal is removed) → step B: incoming knowledge filtered by the merged ledger (head already covered → skipped; otherwise quarantined copy + `blocked_by_tombstone`) → step C: deterministic same-uid confluence (identical head or incoming head in local ancestors → skipped; local head in incoming ancestors → fast-forward; diverged heads → deterministic content merge, reported under `merged`), slug collisions renamed via `_unique_k_slug`; incoming topics are written only when their head hop is not tombstoned and the topic_id does not exist locally (`topics_skipped` otherwise). `--dry-run` validates and previews without writing |
| `td doctor` | `[--rebuild] [--pending status\|forward\|abort] [--yes]` | See §7: no args = self-heal inspection + repair reports + seal/hash/index reports + the top-level advisory `sync_hook` object (§7.3, never changes the exit code); `--rebuild` = forced cold rebuild; `--pending` = the three-state `.topicdock-tombstone-pending.json` diagnosis/convergence/archive loop (§7.1) |

Every command except `td init` runs the seven-step self-heal on startup under an exclusive lock (repair when possible; unrepairable corruptions or a changed ID cascade-delete; healthy topics are never blocked). While a **stuck `.topicdock-tombstone-pending.json`** exists, the write command family — `td save`, `td k save`, `td merge`, `td delete` / `td k delete` / `td import` (including their `--dry-run` preview paths), `td k merge`, `td export`, `td undo` — fails closed at the command entry with `INVALID_INPUT` exit 7 (`pending_stuck`); read commands and `td doctor` (without `--pending`) run normally, and `td init` is unrestricted. See §8.

### 1a. The `td k` subcommands (7)

| Subcommand | Signature | Core behavior |
|---|---|---|
| `td k save` | `--stdin \| --json-file <path> [--amend] [--force-merge]` | Independent knowledge write path (payload schema §2a): `(base_rev_oid, base_sha)` two-factor CAS over the knowledge md text (new creation passes `null`/empty and returns a `similar_knowledge` hint — 0..3 existing docs with title/summary/alias token coverage `score >= 35`, descending); section mutations `upsert_section`/`delete_section`/`reorder_sections`/`patch_meta` (a section object is exactly `{sec_id,title,role,insight,body,examples}`; `patch_meta` accepts only readable fields — identity/lineage keys are engine-computed and payload-tamper-proof); monotonic `rev_seq`; ordered atomic writes krev → `knowledge/<slug>.md` → tombstone cleanup (recover_uid revival) in one DB transaction + one shared undo entry (`op_type: "k_save"` / `"k_amend"`); with `--amend` a `.topicdock-amend-pending.json` window record (with `k_entries`) guards the crash window; **publish-seal degradation**: when an amend targets an **existing** doc whose head is already sealed in `.topicdock-published.json` (or that ledger is corrupt = fail-closed), the in-place amend auto-degrades to a normal next revision (`rev_seq + 1`, new parent chain, `degraded: true` in the response, **no** amend-pending record, undo `op_type: "k_save"`), so a sealed cross-device revision is never rewritten in place — new creations and `recover_uid` are outside this guard and keep the literal requested `amend` semantics |
| `td k list` | `[--domain <d>] [--filter "<kw>"] [--page P] [--page-size 10] [--all] [--detail compact\|expanded]` | Two-layer paged view; global continuous numbering (1-based, `updated_at DESC, k_slug ASC`, filters/pagination never renumber); JSON carries a `domains` count map; three-state `hint` (empty library → save onboarding / filter zero-hit / page overrun); human mode: domains overview bar → strict two layers (domain → 2-line compact entries) — the third layer (section menu `1.1/1.2…`) unfolds only when `total<=3` or `--detail expanded`; bottom action guide is exactly `操作: 看 1（阅读全文） / 聊 1（挂载深聊） / 下一页 / 只看 <领域> / 删 1` — whole-doc reading focus, no per-section `目录`/`看 1.2` inducements (section access goes through the mount/point view); emitted only when `total > 0` (an empty library shows no action bar); never wide Markdown tables |
| `td k use` | `[<k_slug\|index\|index.sec>] [--section <S1,S2>]` | No selector: 0 docs → save onboarding list shape; exactly 1 → direct mount; >=2 → the `td k list` view. With a selector: mounts the tutorial body + `k_uid`/`rev_seq`/`head_rev_oid`/64-hex `base_sha` + 1-hop `relations` + `active_topics`; `index.sec` and `--section` inline only the picked sections (single-section picks also carry the full `section` object); unknown sec_id/ordinal → `INVALID_INPUT` exit 7 |
| `td k view` | `<k_slug\|index\|index.sec> [--outline] [--section <S1,S2>] [--with-extensions [--max-chars <N>]] [--export-reader \| --export-reader-auto]` | Read-only point view: `index.sec` dot access mounts the single section; `--outline` (without `--section`) returns the chapter directory (`outline` entries `{index: "<pos>.<n>", sec_id, title, role, insight}` + `hint`) with 0 file opens; `--section` slices. **Human mode renders the whole tutorial as one coherent document** (`# <title>` → one meta line → `> <summary>` → `适用边界:` → per section `## <title>` + `核心要点:` + verbatim body + `例：` block → non-empty `关联知识`/`绑定主题` tails), with no machine credentials (`k_uid`/`head_rev_oid`/`base_sha`/`rev_seq` never emitted); long lines folded per §3. Opt-in extension aggregation, fuse states, JSON additions, reader export, and flag guards: see the `td k view` notes below the table |
| `td k match` | `--query <kw> [--query <kw2> ...] [--domain <d>] [--tier all\|partial\|any]` | Layered BM25 recall over the independent `knowledge_fts` index; ≥1 `--query` required (else exit 7); returns Top≤5 self-truncating outline cards (`knowledge`) + `recall` + optional `hint`; independent cards are strictly ≤1,450 B (indent=2 JSON) with truncation applied in the order outline last item → `valid_for` → `summary` → aliases → **`extends_slug`** → title → domain → k_slug, each append of `"…"`. A matched doc with outgoing `extends` edges whose closure-resolved target is not itself carries `"extends_slug": "<smallest resolved live k_slug, fallback dst_slug>"` (inserted after `aliases`, before `title`; shrunk to empty → key omitted); non-companion docs omit the key and the single-argument call shape is unchanged |
| `td k delete` | `<expr> [--dry-run] [--yes]` | Preview (default/`--dry-run`): index expressions `2,4~6` / `keep 1,3` over the same global numbering as `td k list`; items carry `exported`, `referenced_by_topics`, `referenced_by_knowledge`, `exclusive_revs`; the incoming-relation scan is closure-penetrating (`dst_k_uid IN knowledge_target_uids(conn, k_uid)`), so companions attached anywhere on the absorbed lineage are listed in full while self-edges are ignored; execution `--yes` accepts only an explicit comma-separated k_slug list; exported docs (or, while the seal ledger is corrupt, docs conservatively treated as possibly exported) are recorded as `kind: "knowledge"` tombstones through a `v: 2` journal before the commit; `recover_uid` revival of a tombstoned doc restarts at `max_rev_seq + 1` |
| `td k merge` | `<src_slug> <dst_slug> [--summary "..."] [--actor <name>] [--model <id>]` | Merges src into dst: dst gains a new revision with `parents = [dst_head, src_head]` (≤16-entry deduped `ancestor_oids`, time-interleaved), `absorbed_uids = dst.absorbed_uids + src.k_uid + src.absorbed_uids`, src's `topic_knowledge_refs` rows deleted and dst rewritten in the same transaction; an exported src (or, while the seal ledger is corrupt, a conservatively-treated src) gets a tombstone with `merged_into_uid = dst.k_uid`; a `v: 2` `k_merge` journal (with `old_dst_md` and both-sides SHA-256 fingerprints) guards the crash window; undo entry `op_type: "k_merge"`. **Self-referential cleanup**: after absorption every `dst` relation whose resolved target falls in the self-set `{dst.k_uid} ∪ absorbed_uids ∪ knowledge_target_uids(dst)` is silently dropped (fixes the `C extends C` deadlock of `td k merge M C`); the self-set is frozen before the new revision is finalized because `knowledge_absorbed` is not yet updated at that point. **2-hop-chain refusal**: a merge that would leave `dst` holding both an outgoing `extends` and an incoming `extends` companion — counting a companion of `src` that is transferred onto `dst` by the absorption, while `dst`'s own edges and already-absorbed src edges stay internal — is rejected as `INVALID_INPUT` (exit 7) before any write; the self-cleanup runs first, so the refusal sees the cleaned outgoing set |

**`td k view` human rendering** (exact display contract for compatible implementations; long lines folded per §3):

- **Title + meta line**: `# <title>`, then one meta line assembled from non-empty parts only, joined by ` · `:
  `领域: <domain>`; `概念标签: <alias> · <alias> …` (alias list joined by ` · `); `更新: <YYYY-MM-DD>`
  (first 10 chars of `updated_at`). Empty aliases omit the whole `概念标签:` segment (no dangling label,
  no double spaces); empty domain/updated parts are likewise omitted.
- **Summary + boundary**: a `> <summary>` quote line only when summary is non-empty; then
  `适用边界: <valid_for>` emitted **only when `valid_for` is non-empty**.
- **Sections** (in tutorial order): `## <title>`; `核心要点: <insight>` only when insight is non-empty;
  the section body verbatim line by line; then each example as three lines:
  `例：<title>` / `场景: <scenario>` / `结论: <takeaway>`, with an empty line before each example.
- **Tails** (only when non-empty): `关联知识:` followed by `- <target_slug>（<target_title>）` lines
  (append `: <note>` when note is non-empty; omit the parenthesized title when title is empty);
  then `绑定主题:` followed by `- <topic_id>（<title>）` lines (omit the parenthesized title when empty).
- **Forbidden noise**: never emit `[S1]` section tags or `(role=…)` attributes, and never emit machine
  credentials (`k_uid` / `head_rev_oid` / `base_sha` / `rev_seq`) in human mode — agents mount via
  `td k use` or read `--json`.

**`td k view` extensions and reader-export notes** (details kept out of the table row above):

- **Opt-in `--with-extensions`** (full-document reads only) aggregates 1-hop incoming `extends` companions
  resolved through the `knowledge_target_uids` closure (`src_k_uid != main`, deduped by `src_k_uid`,
  ordered `updated_at ASC, k_slug ASC`). Each `.md` is loaded fail-soft: unreadable companions report
  `status: missing|corrupt` with `rendered_chars: 0` and a `warnings[]` entry, and the main document
  always remains readable.
- **4-state deterministic fuse**: `raw_count == 0` → `none`; all companions unreadable → `degraded`;
  `1..2` readable and `main_chars + Σ rendered_chars <= max_chars` (effective default `12000`) → `inline`;
  otherwise → `fused`. `main_chars` / `rendered_chars` use the shared `_build_k_view_lines` coherent text.
- **JSON additions**: `extensions[{k_uid,k_slug,title,summary,note,section_count,rendered_chars,status}]`
  + `extensions_mode` + `warnings[]`; public `extension_docs[]` appears **only for `inline`**; the internal
  `_extension_docs` never leaks. Default `td k view` / `td k use` keep the exact 15-key payload.
- **Reader export**: `--export-reader` always exports; `--export-reader-auto` (requires `--with-extensions`)
  exports only when `fused`; both together = always. Both are plain flags order-independent with the
  positional `selector` (`td k view --export-reader 2` parses). The unfolded sentinel-headed Markdown
  (`<!-- topicdock-reader-export: read-only human copy; do not ingest into td k save -->`, main + all
  readable 1-hop companions) is built under the lock, then written **after releasing `exclusive_lock`**
  to a live `TMPDIR`-resolved `<tmp>/topicdock-reader/<sha256(realpath(store.root))[:8]>-<k_slug>.md`
  (dir `0o700`, `lstat` non-symlink/owner check on POSIX, `realpath` outside store, atomic `0o600` write).
- **Reader-export result contract**: success sets `exported_reader_path: "<abs>"` and human mode prints
  the single physical line `临时阅读文档: <abs>` (fold-exempt); an attempted-but-failed export is fail-soft
  (`exit 0`, `exported_reader_path: null`, `warnings[]`); `--export-reader-auto` that does not trigger
  (`none`/`degraded`/`inline`) **omits** the key and writes no file.
- **Flag-combination guards (INVALID_INPUT exit 7)**: `--with-extensions` + `--outline`;
  `--with-extensions` + section slice (`index.sec`/`--section`); `--max-chars` without `--with-extensions`;
  `--max-chars < 1000`; `--export-reader-auto` without `--with-extensions`; export flags + `--outline`.

---

## 2. `td save` payload schema (`--stdin` / `--json-file`)

```json
{
  "topic_id": "auth-refactor",
  "title": "认证模块无状态 JWT 改造与灰度迁移",
  "base_hop": "H003",
  "base_sha": "a1b2c3d4e5f6",
  "session_id": "ses-01",
  "actor": "opencode/architect",
  "model": "opencode-go/gemini-4-argon",
  "summary": "敲定 Refresh Token 旋转机制 [C3]，推进设计记录至 [A2] 断点",
  "next_focus": "拍板 [Q1] Webhook 鉴权边界并完成 design.md 落盘",
  "parent_hops": ["H003"],
  "mutations": [
    {"op": "create", "track": "C", "statement": "...", "evidence_status": "inferred", "basis": "...", "rationale": "...", "evidence_detail": "...", "review_cond": "..."},
    {"op": "update", "item_id": "A2", "state": "~", "statement": "编写 `design.md` 接口契约与错误码定义", "basis": "待敲定 Q1 回调签名头格式", "rationale": "..."},
    {"op": "overturn", "from_item": "C1", "statement": "...", "basis": "...", "rationale": "...", "evidence_detail": "...", "review_cond": "..."},
    {"op": "resolve", "from_item": "Q1", "into_track": "C", "statement": "...", "evidence_status": "verified", "basis": "..."},
    {"op": "fold", "from_items": ["A1", "A2", "A3"], "statement": "完成第一阶段网关鉴权原型、契约设计与中间件开发"}
  ],
  "artifacts": [
    {"name": "网关架构设计记录", "path": "/abs/path/to/design.md", "note": "定义 JWT 载荷字段与公钥轮换接口"}
  ]
}
```

- `topic_id`: `^[a-z0-9][a-z0-9-]{0,63}$`, immutable after creation; `title`: any language, changeable anytime (empty/absent = keep/inherit).
- `actor` normalization: `null`/whitespace → `""` (never stored as `"None"`); `model` (optional): `null`/absent/whitespace-after-`strip()` → key not written; a non-`None`, non-`str` value → `INVALID_INPUT` (exit code 7); stored as the `strip()`-ed value; a new hop never inherits the parent hop's `model`; on `--amend` a non-empty string updates it, absent/whitespace keeps the original.
- `base_hop: null` = create a new topic (scenario 1); the response then carries an optional `similar_topics` key — `[{topic_id, title, score}]`, 0..3 **existing** topics with `score >= 35` (title token coverage: `score = round(100 × matched / |title tokens|)`, a 0-100 percentage; the new topic's own id is excluded; bm25 tie-break) in descending score order, computed before the write from the payload `title` (or `topic_id` fallback); `[]` = computed with no similar topic, key omitted = the computation failed (fail-open, creation unaffected and exit code unchanged) or the save is not a new-topic path; `base_sha` rule: full 64-hex equality, or >=12 chars forming a prefix of the current `topics.md_sha256`.
- **`--fork-as <new_id>`**: the payload `topic_id` = the source topic id, `--fork-as` = the new id (regex-valid and nonexistent); source = the state at base_hop (ancestor forks skip the sha check); the new first hop gets `parents=[base_hop]` and all items copied as `op=inherit, origin=src:item@<initial-creation-hop>` + the payload's mutations stacked in the same hop; combining with `--amend`/`--force-merge` is always `INVALID_INPUT`.
- `artifacts` flow: omitted/`null` → inherit the base_hop snapshot; `[]` → clear; a new list replaces the snapshot with every explicit entry retained verbatim; liveness is reported on read (`artifacts[].status` `ok`/`moved`/`missing`).
- `fold` preconditions: every `from_items` entry exists and is `[x]`, otherwise `INVALID_INPUT`.
- `retract` form: `{"op": "retract", "item_id": "<id>"}` (removes a mistaken item without moving it into `[R]`).
- `state` semantics: on `create`, the A track accepts `x`/`~`/space with space as the default (key absent = space; the current validation is unchanged); on `update`, `state` applies to `[A]` items only. Carrying `state` on a non-A-track `create`/`update` → `INVALID_INPUT` (exit 7) — a non-A-track update carrying `state` is no longer silently ignored.
- **Payload whitelist (per-op exact key sets)**: unknown keys → `INVALID_INPUT` (exit 7) with **all** unknown key names listed in the error message. The check is pinned at the `_save_locked` entry, before the branch tree (new topic / `--fork-as` / `--force-merge` / `STALE_BASE` early exit), so it holds on every save path. Top-level allowed keys: `topic_id`, `title`, `base_hop`, `base_sha`, `session_id`, `actor`, `model`, `summary`, `next_focus`, `parent_hops`, `mutations`, `artifacts`, `knowledge_refs`, `refresh_knowledge_refs`, `knowledge_mutations`. Mutation keys by op — common set `op`/`statement`/`basis`/`rationale`/`evidence_detail`/`review_cond`/`evidence_status`, plus:

  | op | keys beyond the common set |
  |---|---|
  | `create` | `track`, `state` (A-track only) |
  | `update` | `item_id`, `state` (A-track only) |
  | `overturn` | `from_item` |
  | `resolve` | `from_item`, `into_track` |
  | `fold` | `from_items` |
  | `retract` | none — a `retract` mutation carries **only** `op`/`item_id` (the common set does not apply) |

- **Joint knowledge distillation (three keys)**:
  - `knowledge_refs` (list of `{k_uid, k_slug, rev_oid, note}`): the binding snapshot written into the new head hop's header extension key (not part of the 13-key `compute_hop_oid` hash). Omitted → inherit the base hop's snapshot; explicit `[]` clears it; explicit list = uniform refresh review (`refresh` semantics below), unknown/missing heads whose reference is kept keep the original `rev_oid`, and references to docs whose head is tombstoned as `deleted` (and not touched in the same round) are pruned automatically (dead-link removal).
  - `refresh_knowledge_refs: true` (or an explicit `knowledge_refs` list) refreshes `rev_oid` to each live doc's current `head_rev_oid` — this is the only way a `suspect` binding becomes `ok`; without it a stale binding is never silently refreshed.
  - `knowledge_mutations` (array): each element is a full `td k save` payload (§2a); k_uid/k_slug must not repeat within one batch; entries are written into the same hop transaction and the same undo entry, and the new revision is auto-bound into the current hop's `knowledge_refs`. Each entry independently follows the §2a rules — including publish-seal amend degradation, so a sealed knowledge head carried by a joint `td save --amend` becomes `rev_seq + 1` and the joint amend-pending record's `k_entries` carries the resulting new oid.
- **Separator guard**: a mutation `statement`/`basis` must not embed a complete item separator (` — 依据(verified): `, ` — 依据(inferred): `, ` — 原因: `, ` — 断点: `), and `basis` must not begin with one without a leading space (the structural separator's trailing space would complete a splice-boundary fake separator). A hit on any mutation of any op (create/update/overturn/resolve/fold, across the new-topic / amend / fork / force-merge payload paths) → `INVALID_INPUT` (exit code 7) with the item context; put the basis/reason/breakpoint text in the `basis` field and let the renderer add the structural separator. Ordinary punctuation such as `— ； （ ） 「」 ·` is unaffected; hop rich fields (`rationale`/`evidence_detail`/`review_cond`) are out of scope.

### ops state-transition matrix (7 ops × md changes × shard changes × amend merge rules)

| Op | Tracks | Change to top-level `topics/<id>.md` | Change to `hops/hop-NNN.md` and `item_hops / item_links` | Same-hop `--amend` merge rule |
|---|---|---|---|---|
| `create` | `C / R / Q / A` | Allocates a new number `next_seq[T]++` and appends to the matching section | Writes `### [<new_id>] (op=create, ...)`; `item_hops` records `op='create'` | Keeps `op=create` |
| `update` | `C / R / Q / A` | Updates the given `item_id`'s body, basis, or action state `[x/~]` in place | Writes `### [<id>] (op=update, ...)`; `item_hops` records `op='update'` | If the item was just `create`-d in this hop, the merged block keeps `op=create` (body updated); otherwise stays `op=update` |
| `overturn` | `C -> R` | Removes `from_item` from `[C]`, allocates a new `R<n>` appended to `[R]` tagged `(原立H_orig→推翻H_cur)` | Writes `### [R<n>] (op=overturn, from=C<k>, origin=...)`; records `item_links` | If the overturned `C<k>` was created in this hop, replaced directly by `R<n> (op=create)` |
| `resolve` | `Q -> C / R / None` | Removes `from_item` from `[Q]`; if `into_track='C'` or `'R'`, also creates the new item | Writes `### [Q<k>] (op=resolve)` (and the new `### [C<n>]`); records `item_links` | If `Q<k>` was created in this hop and resolved in the same hop, converges into the result item |
| `fold` | `A -> A` | Removes the given completed `- [x] A_i` rows, allocates a new `- [x] A_new` summary row in their place | Writes `### [A_new] (op=fold, from=A1+A2+A3)`; records `item_links` | Unions the `from` sets |
| `inherit` | `C/R/Q/A` on fork/consolidation | On fork or `td merge`, copies source items into the target top-level file per the target's `next_seq` | Writes `### [<id>] (op=inherit, origin=<src_topic>:<src_id>@<hop>)`, chaining cross-topic `trace` | Keeps `op=inherit` |
| `retract` | `C / R / Q / A` | Removes a mistaken or abandoned item (does not move into `[R]`) | Writes `### [<id>] (op=retract)` | If created in this hop, cancelled directly within this hop's shard |

Payload mutations are normalized into a HopBlock sequence and pass one by one through the single replay kernel `apply_hop_block` (both directions use the same function); a payload incompatible with topic state (e.g. `[retract X, update X]` illegal order, self-referencing fold) → `INVALID_INPUT` with **zero writes**.

---

## 2a. `td k save` payload schema (`--stdin` / `--json-file`)

```json
{
  "k_slug": "bm25-and-fts5-recall",
  "base_rev_oid": "v1:<64-hex>",
  "base_sha": "a1b2c3d4e5f6",
  "title": "BM25 与 FTS5 分层召回机制",
  "domain": "retrieval",
  "aliases": ["BM25", "FTS5"],
  "summary": "BM25 打分的直觉与算式，以及 FTS5 分层召回的落地方式",
  "valid_for": "SQLite 启用 FTS5 的平台",
  "sections": [
    {"sec_id": "S1", "title": "BM25 的直觉与算式", "role": "mechanism",
     "insight": "从词频到打分，一个算例讲透", "body": "...",
     "examples": [{"title": "…", "scenario": "…", "takeaway": "…"}]}
  ],
  "mutations": {"upsert_section": [ {...} ]},
  "relations": [{"type": "related", "target_slug": "…", "target_uid": "<32-hex>", "note": "…"}],
  "origin_topics": [{"topic_id": "auth-refactor", "topic_uid": "<32-hex>", "summary": "…"}],
  "absorbed_uids": [],
  "actor": "opencode/architect",
  "model": "opencode-go/glm-5-3-flash"
}
```

- **Payload whitelist (exact key set)**: `k_slug`, `k_uid`, `base_rev_oid`, `base_sha`, `recover_uid`, `amend`, `title`, `domain`, `aliases`, `summary`, `valid_for`, `relations`, `origin_topics`, `absorbed_uids`, `sections`, `mutations`, `actor`, `model` — unknown keys → `INVALID_INPUT` (exit 7). A section object carries exactly `{sec_id, title, role, insight, body, examples}`; an example `{title, scenario, takeaway}`; a relation `{type, target_slug, target_uid, note}`; an origin `{topic_id, topic_uid, summary}`.
- **CAS**: `base_rev_oid` must equal the live `head_rev_oid` (`"v1:<64-hex>"`, `null`/`""` = new creation) and `base_sha` must be a ≥12-hex prefix of (or equal to) the knowledge md's text SHA-256; either mismatch → `STALE_BASE` payload (`{"status": "STALE_BASE", "scope": "knowledge", "k_slug", "current_rev_oid", "current_sha", "base_rev_oid", "base_sha"}`, exit 4 — the Topic-side absorption flow of §5 applies with `k_slug` in place of `topic_id` and `current_rev_oid` in place of `current_head`). When the live doc exists, the payload additionally carries `current_rev_seq` / `current_title` / `last_actor` (the doc's stored cross-session attribution), so the absorption/overwrite decision needs no extra read round; `--force-merge` replays on top of the current head (last write wins).
- **`amend`**: `true` (or the `--amend` flag) rewrites the current revision in place keeping `rev_seq`; the crash window is guarded by a `.topicdock-amend-pending.json` record `{"hop_id": "", "expected_sha": "", "k_entries": [{"k_slug", "k_uid", "old_rev_oid", "new_rev_oid", "expected_md_sha"}]}` (the composite format — a plain topic amend uses the first two keys only; see §8). **Publish-seal degradation**: when the requested amend targets an existing doc whose `head_rev_oid` is listed in `.topicdock-published.json` (or that ledger is corrupt → fail-closed), the amend is resolved up front to `amend_effective = false` (`degraded: true`, `rev_seq = old + 1`, parents `[old head]`); that single resolved flag then drives the `rev_seq` algebraic check, the amend-pending journal gate (no journal is written when degraded), the undo `op_type` (`"k_save"` when degraded, `"k_amend"` only for a real in-place amend) and the response `amend` (the effective value) / `degraded` fields — a client retrying an amend against a sealed head always gets a fresh revision instead of overwriting a published one. **Cross-actor degradation (C4)**: when the doc's stored `last_actor` and the payload `actor` are both non-empty and their actor *subjects* (the value before any legacy `@<model>` suffix) differ, the amend likewise degrades to a normal next revision (`amend_effective = false`, `degraded: true`, `rev_seq + 1`, zero persisted-format or 17-key `compute_krev_oid` change) — an amend by a different actor subject is treated the same as a session/actor switch. Both guards resolve up front and compose (either one sets the same degraded resolution); the guard is scoped strictly to amending an **existing** doc: new creations (`base_rev_oid` null/empty) and `recover_uid` keep the literal requested `amend` semantics unchanged (response `amend`, amend-pending record, undo `op_type: "k_amend"`) and never degrade.
- **`recover_uid`** (mutually exclusive with `base_rev_oid`): revive a tombstoned/killed doc from its 32-hex `k_uid`; the new `rev_seq` restarts at `tombstone.max_rev_seq + 1`, the tombstone row is cleared, and an isolated `.corrupt` lineage must pass `_validate_corrupt_lineage` (rev_seq ≥ 1, OID shape, ancestors ≤16) before recovery; the original text goes into the undo `pre_files`.
- **Write-time relation hygiene (diff-only, 2-pass batch-aware)**: only **added** `(type, target_uid)` pairs are validated — compared against the stored doc's relations, so note-only edits on an existing pair and every legacy/orphaned relation (including non-whitelisted types and dead targets) pass through untouched and never brick an old doc. The check runs as a second pass over the whole `knowledge_mutations` batch on the **candidate** (pre-normalization) relations, so batch-created/updated docs are visible to each other regardless of order (`[C(extends M), M(new)]` and `[M(new), C(extends M)]` both succeed). For each added pair: (1) `type` ∈ {`requires`, `extends`, `contrasts`, `related`} — exact, no whitespace; (2) `target_uid != doc.k_uid` (no self-loop). An added `extends` additionally requires (3) at most 1 effective outgoing `extends` on the saved doc; (4) `target_uid` locally resolvable (live doc / same batch / `knowledge_absorbed` closure target); (5) the resolved target holds no outgoing `extends` (no 2-hop chain); (6) the saved doc has no incoming `extends` companion (DB through the absorption closure + same batch). Any violation → `INVALID_INPUT` exit 7 with zero writes. **Roundtrip guarantee**: every candidate relation must survive `render → parse` verbatim (the disk syntax only re-reads `type` matching `^[a-z0-9_]+$` with a non-empty `target_slug`); a relation that would be silently dropped or altered — uppercase/hyphenated/whitespace-padded types, empty `target_slug`, multi-line notes — fails closed with `INVALID_INPUT` exit 7 before any file or DB write, so a stored doc can never lose a relation the payload asked for.
- **Mutation whitelist**: `mutations` accepts only `upsert_section` / `delete_section` / `reorder_sections` / `patch_meta`; `patch_meta` accepts only `{title, domain, aliases, summary, valid_for, relations, origin_topics, absorbed_uids}` (identity and lineage keys are engine-computed).
- **`sections` vs `mutations`**: `sections` (full replacement list) is for creation; `mutations.upsert_section` merges by `sec_id`. `role == "mechanism"` requires ≥1 example; the write-time limits of `references/markdown-spec.md` §4.2 apply at the write entry. `sec_id` must match `^[A-Za-z0-9_]+$` and `role` must match `^[A-Za-z0-9_-]+$`, enforced on the raw payload value before any disk write (no `strip()`: empty string, `null`, non-string, leading/trailing whitespace, or a trailing newline are all rejected) — violation → `INVALID_INPUT` (exit 7).
- Response fields: `status/k_uid/k_slug/rev_seq/head_rev_oid/base_sha(full 64 hex)/amend/echo`; `degraded: true` appears **only** when an amend was auto-degraded — by the publish seal or by the cross-actor `last_actor` rule (the key is absent otherwise, so the unsealed same-actor amend response shape is unchanged); a new creation with similar docs additionally carries `similar_knowledge[{k_uid,k_slug,title,score}]` (0..3, `score >= 35`, descending; `[]` = none; fail-open when the computation errors).

---

## 3. Output JSON contract (`--json`; `status` maps 1:1 to exit codes)

`--json` output is byte-for-byte stable: each command emits exactly `json.dumps(result, ensure_ascii=False, indent=2)` plus a trailing newline, and the human-readable display layer described below never alters it.

| Command | Success payload fields |
|---|---|
| `init` | `status/store_dir/scope/created(bool)` |
| `save` | `status/topic_id/head_hop/base_sha(full 64 hex)/amend/degraded/created{track:n}/echo(⚓ line)/conflicts[]/overwritten[]`; on fork success `topic_id` = the new id; new-topic saves (`base_hop: null`) additionally carry `similar_topics[{topic_id,title,score}]` (0..3 existing topics, score = 0-100 title-token coverage percentage with score ≥ 35, descending; `[]` = none; key omitted on computation failure, fail-open), rendered through the generic key/value output rendering in both `--json` and human-readable modes; when the payload carried `knowledge_mutations` the response additionally carries `knowledge[{k_uid,k_slug,rev_oid,rev_seq}]` (one entry per written doc) |
| `use` | `status/topic_id/text(md full text)/head_hop/base_sha(full)/artifacts[{name,path,note,status: ok\|missing\|moved,new_path?}]/bound_knowledge[{k_uid,k_slug,bound_rev_oid,note,status: ok\|suspect\|merged\|deleted\|missing,head_rev_oid?,title?,rev_seq?,last_rev_oid?,max_rev_seq?,merged_into?,merged_into_slug?}]` (fixed; `[]` when unbound); with `--knowledge` also `knowledge[<mount payloads>]`; with `--trace` also `traces{...}`; no selector and 0 topics → `{status, topic_id: null, note}`; >=2 → first-page list fields + `hint`. Human mode: multi-line — `text`/`traces`/`knowledge[].text` are emitted line by line, with long lines folded (see "Human-readable rendering" below) |
| `list` | `status/page/page_size/total/items[{index,topic_id,title,updated_at}]`; human mode: `items` renders one element per line (`- index: …` blocks) with folding (see below) |
| `match` | `status/results[{topic_id,title,updated_at,tier,matched_terms,score,full(bool),text?(top-5 full text),head_hop?,base_sha?,artifacts?,traces?}]` (`tier` ∈ `all|partial|any` = cumulative hit breadth, `matched_terms` = hit token count; `head_hop`/`base_sha`/`artifacts` attach to the top <=5 `full: true` items; `traces` additionally when `--trace` is given). With `--scope all` (default) the payload additionally carries `knowledge[Top≤5 outline cards]` (+ `knowledge_unavailable: true` on knowledge-FTS degradation); with `--scope knowledge` the payload is `status/knowledge/recall/hint` (no `results`). Non-`--recent` calls additionally carry `recall{all_terms,partial,any_term,total,returned}` (`all_terms` = topics whose tier is `all`; `partial` = topics whose tier is `partial`; `any_term` = the union count of all three tiers — cumulative, **not** the any-tier count; `total` = topics in the store; `returned` = entries actually returned; on `--scope knowledge` the counts are over knowledge docs) and an optional `hint` (omitted on precise narrow hits); `--recent` entries carry `score: null` with no `tier`/`matched_terms`, and the payload has neither `recall` nor `hint`. Match **locates only** — the formal mount is always completed by `td use <id>` / `td k use`; a match hit (including its `text` field) is never the mount credential. Human mode: one block per hit — separator line + `topic_id`/`title`/`tier`/`matched_terms`/`score`/`head_hop`/`full`/`updated_at` key lines + full `base_sha` on its own line + `artifacts` line by line + decoded `text` line by line + end line; `full: false` hits are metadata-only (no `text`); long lines folded (see below) |
| `trace` | single item: `status/topic_id/item_id/blocks[{hop_id,op,text?,missing?,from_topic?}]/links[]/successor[]/successor_notes[]`; >=2 items: `status/topic_id/item_ids[]/items{<id>: <single-item trace dict>}`. Human mode: `blocks` renders one element per line with each block `text` line by line, folded (see below) |
| `view` | without `--history`: `status/topic_id/text/artifacts[{name,path,note,status: ok\|missing\|moved,new_path?}]/bound_knowledge[...]` (+ `knowledge[<mount payloads>]` with `--knowledge`); with `--history`: `history[{hop_id,created_at,actor,summary,model?,missing?,note?}]` (`model` output only when the hop header has a non-empty `str`); with `--hop <H_id>`: `status/topic_id/hop_id/header{hop_id,topic_origin,title,created_at,actor,summary,next_focus,model?}/blocks[{item_id,op,text}]` (+ `history[]` when combined with `--history`); human mode: `text`/`history`/`blocks[].text` line by line with folding (see below) |
| `delete` | preview: `status/topics[{topic_id,title}]/exclusive_hops/missing_hops`; execute: `status/deleted[]/exclusive_hops/missing_hops` |
| `merge` | `status/topic_id/dst_topic_id/head_hop/base_sha/merged_items{track:n}/merged_from/echo` |
| `undo` | empty stack: `{status,note:"回滚栈为空…"}` (exit 0); success: `status/restored[]/op_type/summary` |
| `doctor` | `status/checks[{name,status: ok\|repaired\|deleted\|invalid\|drift\|rebuilt\|unavailable\|mismatch,detail?}]` (structure in §7); human mode: `checks` renders one element per line, folded (see below) |
| `k save` | `status/k_uid/k_slug/rev_seq/head_rev_oid/base_sha(full 64 hex)/amend/echo(⚓ TopicDock-K line)`; new creations additionally `similar_knowledge[{k_uid,k_slug,title,score}]`; `degraded: true` only when an `--amend` was auto-degraded — by the publish seal or by the cross-actor `last_actor` rule (`amend_effective = false`, `rev_seq + 1`) |
| `k list` | `status/page/page_size/total/domains{domain:count}/items[{index,k_uid,k_slug,title,domain,aliases,summary,section_count,updated_at,outline?}]+hint` (`outline` present per item with `--detail expanded`; `hint` carries the three-state guidance); human mode: domains bar → two-layer compact list → section menu unfolding, per the §1a contract |
| `k use` | `status/k_uid/k_slug/rev_seq/title/domain/aliases/summary/valid_for/head_rev_oid/base_sha/updated_at/text(sections rendered in chapter order)/relations[{type,target_slug,target_uid,target_title,note}]/active_topics[{topic_id,title}]` (+ `section{...}` for a single-section pick); no selector: empty library → list shape with onboarding `hint`, 1 doc → direct mount, >=2 → the `k list` payload |
| `k view` | the `k use` mount payload; `--outline` instead returns `status/...base fields.../outline[{index,sec_id,title,role,insight}]/hint` (0 file opens); `index.sec`/`--section` inline only the picked sections. `--with-extensions` additionally returns `extensions[{k_uid,k_slug,title,summary,note,section_count,rendered_chars,status: ok\|missing\|corrupt}]`, `extensions_mode: none\|degraded\|inline\|fused`, `warnings[]`, and `extension_docs[]` only for `inline`; the internal `_extension_docs` never leaks to JSON. Reader export adds `exported_reader_path: "<abs>"` on success or `null` on a fail-soft attempt; the key is omitted when `--export-reader-auto` does not trigger. The default payload stays exactly the 15 mount keys |
| `k match` | `status/knowledge[Top≤5 cards{...}]/recall{all_terms,partial,any_term,total,returned}/hint?` — cards carry `k_uid/k_slug/title/domain/aliases/summary/valid_for/tier/matched_terms/score/head_rev_oid/outline` and, for companion docs only, `extends_slug`; strictly self-truncated ≤1,450 B |
| `k delete` | preview: `status/dry_run: true/count/items[{index,k_uid,k_slug,title,domain,rev_seq,head_rev_oid,exported,referenced_by_topics,referenced_by_knowledge,exclusive_revs}]`; execute: `status/deleted[k_slug]/k_uids[]/tombstones_written[k_slug]/exclusive_revs` |
| `k merge` | `status/src/dst/dst_k_uid/rev_seq/head_rev_oid/base_sha/absorbed_uids/src_exported/tombstones_written/echo(⚓ TopicDock-K line)` |
| `export` | `status/format(graph\|bagit)/out/scope/knowledge/topics/hops` + `graph(bool)`; bagit additionally `sealed_oids` (count of oids newly written into the seal ledger) |
| `import` | `--dry-run`: `status/from/dry_run/manifest_verified/tombstones_merged/incoming_knowledge[]/incoming_topics[]`; execute: the dry-run fields + `deleted_locally/quarantined_locally/blocked_by_tombstone/quarantine_reports/topics_imported/topics_skipped/rebuilt(bool)` |

### Human-readable rendering (all subcommands, when `--json` is absent)

- **Multi-line by default.** Nested values are never collapsed into one JSON line: a `dict` renders one line per key (2 spaces of indent per level), a `list` renders one line per element and recurses into a non-empty nested list element (a dict element becomes a `- key: value` block). Structural lines are indented by level, while **verbatim content lines** — the mount `text` and the hop-block `text` inside `traces`/`blocks` on `use --trace`, `match --trace`, and `trace` — are emitted **line by line verbatim at column 0**: their own newlines preserved, no JSON escaping, no added indentation, so markdown headings (`### [C1] …`) and item lines (`- 结论正文: …`) stay intact and are not turned into indented code blocks.
- **Over-long lines are folded.** Every final physical line whose **UTF-8 byte length** exceeds **1200 bytes** is hard-folded at a **code-point boundary** (a multi-byte character is never split); the sole exemption is the reader-export path line beginning with `临时阅读文档: `, which always stays a single physical line and never carries a continuation marker. Each continuation line begins with the continuation marker, whose exact literal is pinned here:

  **`↪ `** — `U+21AA` RIGHTWARDS ARROW WITH HOOK followed by one `U+0020` space.

  The marker contains no ASCII `-`, no `—`, no `:`, no `#`, no `&#`, and none of the four item-separator literals (` — 依据(verified): `, ` — 依据(inferred): `, ` — 原因: `, ` — 断点: `), so it is protocol-neutral: a marker line neither triggers `_split_item_body` mis-splitting nor is consumed as hop content by `parse_hop_md`. Treat the marker as a display-layer artifact only — never copy it back into any `td save` payload.
- **Hard budget.** Every human-mode physical line is ≤ **1500 bytes** UTF-8 (and therefore ≤ 1500 characters, since a character is ≥ 1 byte), i.e. `len(line.encode("utf-8")) ≤ 1500` always holds. This keeps output intact under byte- or character-counting line truncation such as `awk '{print length}'` or `cut -c1-2000` in any locale.
- **`--json` is byte-for-byte unchanged.** JSON mode is always the canonical indented JSON (`json.dumps(result, ensure_ascii=False, indent=2)`) with no folding and no continuation markers; this display layer touches human-readable output only.

⚓ echo line (the `echo` field of `save`/`merge`/`k save`/`k merge`), four formats — the Chinese words below (`新建`, `已封板 → 自动新建`, `无新增条目`) are exact runtime protocol literals, quoted verbatim:

- New topic: `⚓ TopicDock: <id> (<head_hop>@<sha6> 新建 | +1[C] +1[R] +1[A])`
- Sealed degradation: `⚓ TopicDock: <id> (<old> 已封板 → 自动新建 <head_hop>@<sha6> | +1[C] +1[A])`
- Regular / amend / merge: `⚓ TopicDock: <id> (<head_hop>@<sha6> | …)` (amend carries an ` amend` segment; no new items count as `无新增条目`)
- Knowledge save/merge: `⚓ TopicDock-K: <k_slug> (<rev_oid[3:9]>@<base_sha[:6]>)` — `rev_oid[3:9]` is the 6 hex characters after the `v1:` prefix of the new `head_rev_oid`; `base_sha` is the knowledge md text SHA-256 (first 6 shown)

The three sha sources: the CAS `base_sha` = `topics.md_sha256`; the md `## 4.` line sha = the first 12 hex of `hops.md_sha256`; ⚓ = the first 6 of `base_sha`; `use/save` JSON always returns the full base_sha.

**Hop-header line-truncation note (P6)**: the first line of `hops/hop-NNN.md` is the JSON comment header (title/summary/next_focus/artifacts plus the `topic_uid`/`parent_oids`/`origin_oids`/`hop_oid` Merkle fields) and routinely exceeds 2000 characters — reading hop shards directly through line-truncating tools (`cut -c1-2000`, `head -c`, terminal viewport clipping) necessarily breaks that line; this is expected behavior, not corruption. Authoritative field sources are the topic md `## 4.` latest-hop mirror and the hop body blocks; the engine paths are `td trace <topic_id> <item_id>` / `td view <topic_id> --history`.

---

## 4. Exit code table (0-7, complete)

| Code | status | Meaning |
|---|---|---|
| 0 | `OK` | Success (includes the undo empty-stack note and an all-`ok` doctor) |
| 1 | `ERROR` | Unexpected-exception fallback (`{status, error:"<type>: <message>"}`, no traceback) |
| 2 | — (no JSON) | argparse usage error (missing required option / unknown subcommand, etc.) |
| 3 | `UNINITIALIZED_STORE` | Neither the bubble search nor the global dir found a store: `{status, default_global:"~/.topicdock", workspace_local:"<cwd>/.topicdock"}` → bootstrap onboarding |
| 4 | `STALE_BASE` | CAS desync (payload in §5), never applied silently |
| 5 | `TOPIC_NOT_FOUND` / `ITEM_NOT_FOUND` | Topic/item not found (selector resolution failures in use/view/trace/merge/delete, `--yes` referencing a nonexistent id, missing items in multi-item trace; also `td k use/view/delete` selector/`k_slug` resolution failures) |
| 6 | `UNSUPPORTED_SCHEMA_VERSION` | `schema_version > 1` or hop/krev header `v > 1` (guarded before any write/delete) |
| 7 | `INVALID_INPUT` | Input-class errors: payload not JSON / validation failure, `base_hop` not on the first-parent lineage chain, payload referencing vanished item ids (with `vanished_items`), `--fork-as` combined with `--amend/--force-merge`, unmet fold preconditions, illegal/out-of-range delete/k delete expression, empty `--trace` item list (e.g. `","`), write-time relation hygiene violations (non-whitelisted added relation type, self-loop, a second outgoing `extends`, unresolvable or already-chained `extends` target, existing incoming `extends` companion), `td k merge` 2-hop-chain refusal, `UNDO_BLOCKED` (see §6.2), undo-journal-residue entry rejection, `pending_stuck` write freeze (§8), a corrupt `tombstones/index.json` on write paths (`td k delete`/`td k merge`/`td delete` execution/`td export`, failure-closed), `--rebuild` + `--pending` combination, `--yes` without `--pending abort`, `--pending forward`/`abort` with no journal or failing preconditions (§7.1), illegal `v: 2` journal schema on write (refused at the journal entry itself) |

---

## 5. The `STALE_BASE` payload and 5C absorption flow

Mismatch payload fields:

```json
{
  "status": "STALE_BASE",
  "topic_id": "auth-refactor",
  "current_head": "H006",
  "current_sha": "<full 64 hex>",
  "hops_after_base": ["H005", "H006"],
  "changed_items": ["C2", "A1"],
  "conflicts": ["C2"],
  "auto_absorbable": false,
  "hop_summaries": [{"hop_id": "H006", "summary": "..."}, {"hop_id": "H005", "summary": "..."}]
}
```

- `hops_after_base`: new hops after base; `changed_items`: items changed by those hops; **conflict criteria** = the intersection of the item ids touched by the payload's mutations (update/overturn/resolve/fold/retract targets) with `changed_items` (`create` never conflicts), plus header-field conflicts (a payload carrying `title`/`artifacts` while any hop in `hops_after_base` has a `title` or `artifacts` header differing from `base_hop`'s same-named header → `conflicts` includes `"title"`/`"artifacts"`).
- `hop_summaries`: the own chain's latest ≤10 `{hop_id, summary}` entries, newest first — present on both the ordinary mismatch branch and the same-head branch below, so the absorption decision needs no extra read round.
- `auto_absorbable = (conflicts is empty)`.
- **Absorption flow**: `auto_absorbable: true` → re-send with the new base to absorb (call `td use` to refresh the body first if needed; `base_hop: current_head`, `base_sha: current_sha`).
- `auto_absorbable: false` → present the user a two-way choice: `--fork-as <new_id>` fork (no overwrite risk; a fork hitting a same-head sha mismatch can still absorb, without modifying the source topic) or `--force-merge` overwrite (replays on top of the current head, last write wins; the success response attaches `overwritten[]` with elements fixed as `{item_id, by_hop}`; a payload referencing vanished item ids → `INVALID_INPUT` + `vanished_items`, exit 7).
- Special case: same head but sha mismatch (the head was amended by another window) → `{status:"STALE_BASE", reason:"BASE_SHA_MISMATCH_HEAD", changed_items:[], conflicts:[], auto_absorbable:false, hop_summaries:[...]}` (the same latest ≤10 own-chain `hop_summaries` as above); `--force-merge` still passes.
- Precondition: `base_hop` must lie on the current head's first-parent lineage chain, otherwise `INVALID_INPUT` (exit 7).

---

## 6. Narrow-window roll-forward and `UNDO_BLOCKED`

### 6.1 Referenced-hop sha mismatch classification

- **Missing** = broken-link skip, no cascade: `hops.md_sha256` set to `MISSING` (`topics.md_sha256` untouched, keeping CAS stable); trace/view/delete annotate the missing hop; cascade only when the topic's md is also broken and replay needs that hop.
- **The single roll-forward window**: a sha mismatch rolls forward (file wins, recomputing all derived rows and the md via the replay kernel) only when **all** hold: the hop is some live topic's head + `live_refs == 1` + (the md `## 4.` sha prefix equals the new file hash, **or** md and DB are jointly stale = the amend 2→3 / 3→4 crash window) + the file hash matches the `.topicdock-amend-pending.json` record (`{"hop_id", "expected_sha"}`, atomically written before the in-place merge, deleted after the DB commit).
- **All other sha mismatches** (sealed ancestors, non-head, `live_refs > 1`, including syntactically valid manual tampering) and mismatches with no pending record / a mismatching / unparseable / header-mismatched record → treated as **corrupted** → dependent topics handled as "repair when possible, else cascade-delete", with the corrupted hop file physically removed in the cascade.
- **Merge windows (2)(3) narrow roll-forward**: if merge crashes between "dst md written" and "DB not committed", the next startup's crash-adoption step finds the dst head is a consolidation hop whose parents include a surviving src head → completes the consolidation (deleting src rows + src.md); undo has no entry for this window.
- Pending-record deletion is always deferred until after the transaction commits; unowned/already-persisted pending residue is swept by self-heal (the `pending_sweep` report item).

### 6.2 `UNDO_BLOCKED`

No dedicated status: always `{"status":"INVALID_INPUT", ...}` + exit code 7. Three triggers:

1. **Child-hop reference check (always enforced; `--force` does not relax)**: the hop to be removed/restored has later live child-hop references → `{status:"INVALID_INPUT", detail:"UNDO_BLOCKED：跳存在后续存活子跳引用", blocked_hop, child_hop}`. (The detail string is an exact runtime literal.)
2. **Seal-ledger check (always enforced; `--force` cannot bypass)**: the target hop's authoritative `compute_hop_oid` is listed in `.topicdock-published.json`, **or the ledger is corrupt** (fail-closed) → undo is always blocked, including `delete`-type stack entries that carry no `new_hop`.
3. **post_hashes verification (relaxable by `--force`)**: the on-disk file hash disagrees with the snapshot → `{status:"INVALID_INPUT", detail:"UNDO_BLOCKED：磁盘文件哈希与快照不一致（--force 可放宽）", path, expected, actual}`.

Additionally, an undo entry rejection: a `.topicdock-undo-pending.json` journal residue (last rollback interrupted) → `INVALID_INPUT` exit 7; delete that file manually first (heal wiring not implemented — see the known-boundaries section of `references/markdown-spec.md`).

---

## 7. `td doctor` report structure

No args → seven-step self-heal inspection (order: (7) missing/corrupt DB cold rebuild → (6) meta three-source max repair → (3) crash adoption → (1) wild-file cleanup → (2) top-level md repair → (5) referenced-hop classification → (4) orphan-hop cleanup), then appends the two seal/hash reports, the doctor-only `legacy_entity_cleanup` sweep, and returns:

```json
{"status": "OK", "checks": [{"name": "meta_json", "status": "ok"}, {"name": "md_repair", "status": "repaired", "detail": "auth-refactor（重放还原）"}, {"name": "match_index", "status": "ok"}]}
```

- `status ∈ {ok, repaired, deleted}` for the heal steps; the ledger report adds `published_ledger` with `status ∈ {ok, invalid}` (`detail: "无封板记录"` when empty — an exact runtime literal), and `hop_oid_drift` with `status ∈ {ok, drift}` (drift items listed non-destructively; hops without a `hop_oid` key do not count as drift; a per-hop `compute_hop_oid` failure degrades to that hop's report item instead of crashing doctor), and the `match_index` inspection with `status ∈ {ok, rebuilt, unavailable, mismatch}` (`ok` detail carries the schema, row count, and integrity-check result).
- Defined `name` values: `rebuild_db` / `meta_json` / `adopt_crashed` / `tmp_sweep` / `wild_cleanup` / `md_repair` / `hop_missing` / `amend_rollforward` / `pending_sweep` / `orphan_cleanup` / `cascade_delete` / `published_ledger` / `hop_oid_drift` / `legacy_entity_cleanup` / `match_index` / `tombstone_pending` / `knowledge_index` / `tombstones_ledger` / `knowledge_rebuild` / `knowledge_quarantined` / `knowledge_adopt` / `knowledge_md_restored` / `knowledge_md_repaired` / `knowledge_missing_cleaned` / `knowledge_amend_rollforward` / `knowledge_delete_cleanup` / `knowledge_tombstone_cleanup` / `knowledge_merged_cleanup`.
- `tombstone_pending` — appended when a `.topicdock-tombstone-pending.json` exists at inspection time: `repaired` when the startup heal converged it, `invalid` when it is stuck (legal but unconverged) or illegal; not reported on journal-free stores.
- `knowledge_index` — the knowledge FTS5 inspection: `ok` (schema + row count + integrity-check passed) / `unavailable` (SQLite without FTS5) / `mismatch` (integrity-check failure) / `rebuilt` (after `--rebuild`).
- `tombstones_ledger` — the `tombstones/index.json` health: `ok` / `invalid` (corrupt; cold rebuild then adopts survivors without tombstone filtering, and write paths fail closed).
- `knowledge_rebuild` — `--rebuild` only: adoption counts (`纳管 N 个知识包；跳过 M 个；墓碑 K 条`).
- `knowledge_quarantined` — wild/corrupt `knowledge/*.md` files renamed to `<stem>-<suffix>.md.corrupt` quarantine (never re-opened afterwards).
- `legacy_entity_cleanup`（doctor-only, **not part of the seven-step self-heal sequence** — `use`/`match`/`list` and every other read command stay zero-write）: scans live topics whose item rows still contain `&#8212;` bytes **and** whose current md bytes differ from the new semantic chain-replay render. A chain-replayable topic is overwritten in place via the same path as `md_repair` and reports `repaired`, syncing `topics.md_sha256` (the replay render is parse-faithful by construction; no per-item re-check); its `next_seq` floor is the per-track max of the md frontmatter and the DB `next_seq_json`, and the DB `next_seq_json` row is committed **before** the md is overwritten (no dangling transaction that could roll back the watermark after a crash). A chain-unreplayable topic is silently skipped (zero report — its md repair belongs to `md_repair`'s cascade semantics). Rows whose bytes already equal the semantic render — semantic-required entity rows, or literal entity content — are zero-hit/zero-report, so the sweep is naturally idempotent (a second `doctor` adds no report). `&#40;` is not scanned. Legacy entity-free splice-boundary mis-split rows produced by the old engine's per-field escaping gap are outside the cleanup selection set; they are repaired by that topic's next `save` or on an sha mismatch.
- One-time `legacy_entity_cleanup` side effects (documented behavior): changing `topics.md_sha256` makes an already-mounted window see one `STALE_BASE` (`reason: "BASE_SHA_MISMATCH_HEAD"`, not auto-absorbable — refresh with `td use`); the affected hops' undo `post_hashes` mismatch → `UNDO_BLOCKED` unless `--force`.
- `--rebuild` → forced cold rebuild (full-table replay into `topicdock.db.tmp` → `os.replace` atomic swap + old `-wal/-shm` deleted), returning `{status, checks:[{name:"rebuild_db", status:"repaired", detail}...]}`; only topics that are syntactically valid, filename↔`topic_id` consistent, and have complete reachable hop chains are included — corrupted topics are skipped and cleaned up; the existing `.topicdock-published.json` is preserved; the match index is rebuilt with the cold rebuild and reported as `match_index: rebuilt` (`match_index: unavailable` on FTS5-lacking platforms); `knowledge/*.md` is adopted with tombstone filtering and reported as `knowledge_rebuild` + `knowledge_index: rebuilt`/`unavailable`; a corrupt tombstones ledger is reported as `tombstones_ledger: invalid` (adoption proceeds, §4.5 of `references/markdown-spec.md`).

### 7.1 `td doctor --pending status|forward|abort [--yes]`

Option guards (checked before the store lock): `--rebuild` combined with `--pending` → `INVALID_INPUT` exit 7; `--yes` without `--pending abort` → `INVALID_INPUT` exit 7. `--pending status` branches **before** `ensure_store_healthy`, so it performs zero writes on any store state (including stuck/illegal journals); `forward`/`abort` are exempt from the write-command freeze. When no journal exists, `status` → exit 0 with `{status:"OK", action:"status", exists:false, note:"不存在待处理的墓碑 pending 日志"}`, while `forward`/`abort` → `INVALID_INPUT` exit 7.

- **`--pending status`** (pure read-only diagnosis, zero disk writes): journal missing → the note payload above; journal exists → `{status:"OK", action:"status", exists:true, parsed(bool), schema_ok(bool), version?, op?, db_state?, db_detail?, ledger_sha{expected,target,actual}, targets[...], detail}`; an unparseable or schema-illegal journal additionally carries the display-only `observed_hints` dict (best-effort listing of recognizable `op` / `deleted_uids` / `topic_ids` / `plan[].uid` / `plan[].topic_id` / `ledger` uids — pure presentation, never consulted for suppression or writes). `db_state` probes the core tables (committed / uncommitted / missing DB / corrupt DB), `ledger_sha` compares the journal's expected/target ledger SHA-256 against the on-disk `tombstones/index.json`, and `targets` lists per-declared-path file-fingerprint comparisons. Illegal journals stacked on a missing/corrupt DB remain diagnosable exactly here (and via `abort --yes`) — `forward` is unavailable in that state.
- **`--pending forward`** (converge an already-committed journal): three hard preconditions before any disk action, failing any → `INVALID_INPUT` exit 7 with zero writes: ① the journal parses and passes the strict `v: 2` schema (an unparseable journal or schema-illegal journal is directed to `--pending abort --yes` instead); ② the on-disk `tombstones/index.json` passes `read_tombstone_ledger_strict` (a corrupt ledger → exit 7); ③ for `op == "k_merge"`, `file_sha256(dst md) == new_dst_md_sha` (the merge must already be on disk). After the preconditions pass: the journal's ledger entries are merged into the ledger via `_merge_tombstone_entry`; mismatched declared files are fingerprint-checked — matching deferred files are deleted, a mismatching knowledge `.md` is quarantined to `<slug>-<sha8>.md.corrupt`, a mismatching topic `.md`/`hop-*.md` is quarantined to `<stem>-<sha8>.md.corrupt` (with `.gitignore` idempotently patched so the `.corrupt` file is never adopted or resurrected), a mismatching krev shard is skipped and reported; `import_propagate` plan items are executed; then the DB is cold-rebuilt (`_skip_pending=True`) and the journal removed. Success → `{status:"OK", action:"forward", repaired:true, ledger_entries, quarantined[], detail}` (exit 0).
- **`--pending abort`** (archive instead of converge): without `--yes`, a read-only preview with `applied: false` and a `warning` line — a legal committed journal warns「中止将放弃待补写墓碑」, a legal uncommitted journal warns「中止将丢弃回滚信息」, and an illegal journal warns (with `observed_hints` when the JSON parses): archive-unfreeze means the subsequent self-heal/cold rebuild **may re-adopt deleted entities surviving on disk** (a missing/corrupt DB cold-rebuilds everything on disk; a healthy DB's crash-adoption step re-adopts surviving topics), already-committed tombstones not yet written to the ledger are abandoned, and the deletions must be re-run (`td delete` / `td k delete`) after unfreezing to write the tombstones (the local `.topicdock-published.json` seal records remain). With `--yes`: the journal is archived by renaming to `.topicdock-tombstone-pending.json.corrupt` (name collisions get `-1`/`-2` suffixes; the `*.corrupt` gitignore line covers it; the bytes are never destroyed), then the regular self-heal runs — success → `{status:"OK", action:"abort", applied:true, archived:"<name>", checks[...]}`; if the self-heal right after archiving raises, the error detail carries the archived file name (`archived`), and an `UnsupportedSchemaVersion` from that heal keeps its exit code 6 while the detail is wrapped to append the archived file name.
- **Targeted step-② freeze**: while the journal is stuck, the startup heal additionally freezes the targeted-repair steps ② (`_repair_topic_mds` / `_repair_knowledge_mds`) for the paths the journal declares — a conservative narrowing that keeps the 0-user-text-loss guarantee intact. The declared set is exactly `deferred[].path`, plus `old_dst_md_path` for `k_merge` and `plan[].md_path` / `plan[].dead_hops[].path` for `import_propagate`. The freeze applies only while a legal `v: 2` stuck journal is present: an unparseable or schema-illegal journal yields no overlay, so no declared set can be extracted and the store instead follows the A-strict fail-closed path, with the startup heal's crash-adoption (step ③) and wild-file cleanup (step ①) frozen by `pending_stuck`.

### 7.2 Conservative tombstones on a corrupt seal ledger and fail-closed export

- **Corrupt seal ledger during deletion**: when `.topicdock-published.json` is corrupt, all five `any(oid in published ...)` filter points in `td delete` / `td k delete` (execution and preview paths) and `td k merge` bypass per-oid matching and conservatively treat the entity as **already exported**, so tombstones are written and the undo entries carry `tombstone_oids` (undo on them is always `UNDO_BLOCKED`). Two narrowing boundaries hold: (1) a topic whose reachable hop chain is unresolvable is still skipped (no tombstone); (2) the relaxation of the "0-byte tombstone for never-exported entities" optimization applies only within the corruption window. A corrupt `tombstones/index.json` itself still fails the deletion closed (`INVALID_INPUT` exit 7), so both ledgers corrupt simultaneously → exit 7.
- **`td export` fail-closed**: both export formats read the tombstone ledger strictly (`read_tombstone_ledger_strict`); a corrupt `tombstones/index.json` → `INVALID_INPUT` exit 7 (aligned with bagit and the write paths) — no export is produced from a possibly-stale tombstone view.

### 7.3 Advisory `sync_hook` report (top-level, never changes the exit code)

After the `checks[]` array, `td doctor` (both plain and `--rebuild`) always appends a **top-level** `sync_hook` object reading only `<state_dir>/managed-hooks.json` (the installer's hook manifest) and `<state_dir>/recorder-metrics.json` (the watermark recorder's skip counter) — the engine hardcodes no client paths:

```json
{"name": "sync_hook", "status": "ok", "detail": "2 条安装记录", "skip_count": 0}
```

- `status ∈ {absent, ok, drift, stale}`: `absent` (no manifest file, or an empty `hooks` list) / `ok` (every entry's `hook_script_path` exists and its `config_path` still exists) / `drift` (manifest structure illegal, a non-object entry, or an entry whose hook script is missing) / `stale` (scripts intact but a client config path no longer exists). `skip_count` (always present) counts watermark-recorder skip events (per-session lock budget exceeded, ≥250ms → fail-open skip); when non-zero, the detail line carries `；recorder skip_count=<N>`.
- Strictly advisory: the doctor exit code and `status: OK` are never changed by this object; a missing manifest is a normal state for hook-less installs. Watermark GC (>30 days or >200 files, whitelist `^[a-z0-9-]+-[0-9a-f]{16}\.json$` + companion `.lock`) runs as a doctor side effect and never touches `managed-hooks.json` / `recorder-metrics.json` (§10).

---

## 8. `.topicdock-tombstone-pending.json` (strict `v: 2`) and the `pending_stuck` freeze

A deletion/merge/import that writes tombstones journals its full recovery plan to `.topicdock-tombstone-pending.json` (sorted-keys JSON + trailing newline, atomically written) **before** the DB commit; `complete_tombstone_pending` writes the ledger, deletes the deferred files, and removes the journal **after** the commit. A journal surviving a crash makes the store `pending_stuck`.

**Read/write separation while `pending_stuck`**: the write command family — `td save`, `td k save`, `td merge`, `td delete` / `td k delete` / `td import` (including their `--dry-run` preview paths), `td k merge`, `td export`, `td undo` — raises `INVALID_INPUT` exit 7 at the command entry (`{"detail": "检测到卡住的墓碑 pending 日志，写命令已冻结", "pending", "hint": "td doctor --pending status 诊断；forward 收敛或 abort --yes 脱困"}` — exact runtime literals), so suppressed entities can never be modified past the freeze. Read commands and `td doctor` (without `--pending`) run normally; `td init` is unrestricted. The startup heal additionally freezes the journal-declared paths out of repair step ② (targeted topic/knowledge md repair) — see §7.1.

**Strict `v: 2` schema** (`_validate_tombstone_pending`; violations → `_PendingSchemaError`; a journal written by the engine is self-validated before hitting disk, so any non-conforming journal found on disk is external tampering): the top level must be an object; `v` must be exactly `int` `2` (bools/floats rejected — `type(v) is not int`); `op ∈ {k_delete, delete, k_merge, import_propagate}`; SHA-256 fields must be 64-char lowercase hex (rejecting bool/float/non-str), with `expected_ledger_sha` uniquely allowed to be the literal `"MISSING"` (first ledger creation); all paths are store-relative POSIX (`topics/…`, `knowledge/…`, `k_revs/…`, `hops/…`, `tombstones/…`), rejecting backslashes, leading `/`, empty/`.`/`..` segments, and anything resolving outside the store root. Per-op required/allowed keys:

| op | required + optional keys | notes |
|---|---|---|
| `k_delete` | `v`, `op`, `deleted_uids` (non-empty str list), `ledger` (non-empty, strict entry shape), `expected_ledger_sha` (64-hex or `MISSING`), `target_ledger_sha`, `deferred` | `deferred[]` items are exactly `{path, expected_sha}` |
| `delete` | `v`, `op`, `topic_ids` (non-empty str list), `ledger` (non-empty), `expected_ledger_sha`, `target_ledger_sha`, `deferred` | same deferred shape |
| `k_merge` | `v`, `op`, `dst_k_uid`, `dst_slug`, `new_rev_oid` (`v1:`-prefixed), `old_dst_md_path`, `old_dst_md` (str), `old_dst_md_sha`, `new_dst_md_sha`, `new_krev_path`, `created_krev` (strict bool), `new_krev_sha`, `deleted_uids`, `ledger` (may be empty — no tombstone when src was never exported), `deferred` | `expected_ledger_sha`/`target_ledger_sha` present when the ledger is non-empty (or when the keys are present) |
| `import_propagate` | `v`, `op`, `ledger` (non-empty), `expected_ledger_sha`, `target_ledger_sha`, `plan` (non-empty) | `plan[]` knowledge items are exactly `{kind, uid, slug, action: unlink\|quarantine, md_path, expected_md_sha}`; topic items exactly `{kind, topic_id, action: delete_topic, md_path, expected_md_sha, dead_hops[{path, expected_sha}]}` |

Unknown keys anywhere → schema-illegal (never silently dropped); ledger entries must carry exactly `{kind, slug, deleted_at, max_rev_seq, last_rev_oid, covered_oids, absorbed_uids, merged_into_uid}` with `kind ∈ {knowledge, topic}` and natural-number `max_rev_seq`.

**Convergence vs archive**: any command that triggers the startup heal first tries to consume the journal in place (`_consume_tombstone_pending`): a committed journal (DB state already reflects it) converges — ledger merged, deferred files removed, journal deleted, doctor reports `tombstone_pending: repaired`; a `k_merge` journal whose dst has not advanced rolls back the half-applied file state (restores the old dst md from `old_dst_md`, removes the created krev when its SHA matches, keeps src) and clears the journal; a `k_delete`/`delete` journal in the uncommitted state keeps the entities and only clears the journal; a mixed DB state, a journal failing the ledger CAS (`actual ∉ {expected_ledger_sha, target_ledger_sha}`), or a failing fingerprint preflight stays put → `pending_stuck` → diagnose with `td doctor --pending status`, converge with `forward`, or archive with `abort --yes` (§7.1). Never delete a committed journal by hand: its deferred deletions and ledger merge would be silently dropped — always go through `td doctor --pending`.

**`.topicdock-amend-pending.json` composite format**: the topic-amend crash-window record keeps its two-key shape `{"hop_id", "expected_sha"}`; a joint Topic+Knowledge amend (or a standalone `td k save --amend`) appends `"k_entries": [{"k_slug", "k_uid", "old_rev_oid", "new_rev_oid", "expected_md_sha"}]` (an empty `hop_id`/`expected_sha` marks a knowledge-only amend). Self-heal step ② consumes `k_entries` to roll the knowledge md/DB forward to `new_rev_oid` when the on-disk SHA matches `expected_md_sha`; the record is removed after the transaction commits.

---

## 9. Standalone sync hook `scripts/topicdock_hook.py` (probe & hook contract)

Single owner of the lock-free read probe and the per-client hook execution. One file, Python ≥ 3.9 standard library only, no engine import (fast startup; the engine's own layer `55_l5_sync_hook.py` writes the watermarks it reads). The installed command line always ends with `; exit 0`, and the script itself wraps `main()` in a `BaseException` guard — **every invocation exits 0**; unknown arguments, unparseable stdin JSON, a missing store, or any internal failure produce no output instead of an error.

**Accepted-and-ignored flag**: `--managed-by <tag>` (and `--managed-by=<tag>`) is stripped before parsing — installers stamp it for ownership accounting.

### 9.1 Subcommands

| Subcommand | Consumer | Flags | Behavior |
|---|---|---|---|
| `session-start` | TRAE `SessionStart` | `--session-id <id>`, `--client <name>`, `--env-file <path>` (default `$TRAE_ENV_FILE`), `--shell posix\|powershell` (default by `os.name`), `--stdin` | **Appends** `export TOPICDOCK_SESSION_ID="…"` + `export TOPICDOCK_CLIENT="…"` to `$TRAE_ENV_FILE` (PowerShell form: `$env:TOPICDOCK_SESSION_ID = '…'` / `$env:TOPICDOCK_CLIENT = '…'`); the shared per-session env file keeps other `SessionStart` hooks' exports, and a newline is inserted first only when the existing content lacks a trailing newline; empty stdout, exit 0. Then runs the whitelisted watermark GC (§10) off the prompt path |
| `prompt-submit` | TRAE `UserPromptSubmit` | `--session-id <id>`, `--client <name>`, `--stdin` | Reads the session watermark read-only → probe (below). Unchanged → **0 bytes stdout** (no trailing newline; no injection, cache untouched). Changed → one line `{"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "[TopicDock sync] …"}}`. Always exit 0 |
| `probe` | OpenCode V2 plugin, Cursor, manual CLI | `--session-id <id>` or `--stdin --json` (payload keys `session_id`/`sessionId`, `client`), `--client <name>`, `--format json\|pointer` | Session resolution order: flag → stdin JSON → `$TOPICDOCK_SESSION_ID`. `--format` default: `json` when `--json` is given, else `pointer`. `json` → the full probe result JSON; `pointer` → the rendered `[TopicDock sync]` pointer when non-empty, nothing otherwise |

### 9.2 Probe discipline (read-only, lock-free)

- Pre-checks: `<store_root>/topicdock.db` must exist and no `.topicdock-*-pending.json` may exist in the store dir; otherwise `UNAVAILABLE_SKIP`.
- DB open: `sqlite3.connect(<resolved db>.as_uri() + "?mode=ro", uri=True, timeout=0.05)` (POSIX and Windows `file:///C:/...` URIs both valid) + `PRAGMA query_only=ON; PRAGMA busy_timeout=50`. It **never** creates the DB, never checkpoints or unlinks WAL, never acquires `.topicdock.lock`, never runs self-heal.
- `schema_version` must be ≤ 1, else `UNAVAILABLE_SKIP`. A busy-lock `OperationalError` → `BUSY_SKIP`; any other failure → `UNAVAILABLE_SKIP` (both with `changed: false`).
- Per mounted entity, O(1) indexed checks only: Topic (live `head_hop`/`md_sha256` row + `topic_knowledge_refs`; a missing topic → `MISSING_OR_MERGED`); bound-knowledge signatures from the watermark's `known_bound_k` (rev_oid mismatch → `SUSPECT`, unbound → `UNBOUND`, absorbed/tombstoned → `MERGED`/`DELETED` with `merged_into`/`merged_into_slug`); Knowledge keyed by the immutable 32-hex `k_uid` (`head_rev_oid` + md sha + incoming `extends` edges → `new_extensions[]`; missing doc → `knowledge_absorbed`/`knowledge_tombstones` redirect → `MERGED` or `DELETED`).
- An entity whose watermark entry was recorded with `unverified: true` is always reported (the pointer is never silently cleared by a write); only a read command's fresh watermark re-authenticates it.

### 9.3 Probe JSON (`"v": 1`) and pointer grammar

```json
{"v": 1, "status": "OK", "changed": true, "items": [
  {"kind": "topic", "topic_id": "auth-refactor", "state": "ADVANCED", "from": "H001", "to": "H005",
   "active": true, "unverified": false,
   "bound": [{"k_uid": "<32-hex>", "k_slug": "fts5-recall", "state": "SUSPECT"}]},
  {"kind": "knowledge", "k_uid": "<32-hex>", "k_slug": "bm25-intuition", "state": "MERGED",
   "merged_into": "<32-hex>", "merged_into_slug": "bm25-and-fts5-recall", "active": false, "unverified": false}
]}
```

- `status ∈ {OK, BUSY_SKIP, UNAVAILABLE_SKIP}`; `items[]` is empty on skips. No `base_sha` is ever emitted.
- Pointer rendering: `[TopicDock sync] ` + the `active` entity lines joined by ` | `, optionally followed by ` || background: ` + the passive one-line notes; when only background entities changed, the prefix is `[TopicDock sync] background: `. Every token is `re.fullmatch`-validated before rendering (topic/k_slug `^[a-z0-9][a-z0-9-]{0,63}$`, hop `^H\d+$`, item `^[CRQA]\d+$`, k_uid `^[0-9a-f]{32}$`); control characters and ANSI escapes are stripped; the whole pointer is capped at ≤600 characters. 0 stored prose, 0 free text from titles/summaries/statements — stored bytes never reach a pointer.

---

## 10. Ephemeral watermarks, `managed-hooks.json`, and the multi-client installer

### 10.1 Watermark files (`"v": 1`)

- **State root** `resolve_state_dir()` = `${XDG_STATE_HOME:-~/.local/share}/topicdock` — fixed; NOT moved by `TOPICDOCK_WATERMARK_DIR`. **Watermark dir** `resolve_watermark_dir()` = `${TOPICDOCK_WATERMARK_DIR:-<state_dir>/watermarks}` (strictly outside any store). All three legs (engine writer `55_l5_sync_hook.py`, hook reader `topicdock_hook.py`, installer) resolve identically.
- File name: `<client>-<sha256(session_id)[:16]>.json` (client slugified to `[a-z0-9-]`).
- Schema: `{"v": 1, "store_root": "<abs>", "updated_at": "<UTC>", "topics": {"<topic_id>": {"head_hop", "base_sha", "unverified": bool, "seen_at", "active": bool, "known_bound_k": {"<k_uid>": {"rev_oid"}}}}, "knowledge": {"<k_uid>": {"k_slug", "head_rev_oid", "base_sha", "unverified": bool, "seen_at", "active": bool, "known_extensions": ["<k_uid>"]}}}`. `active: true` marks the single directive entity; every other recorded entity is background.
- **Base-equality rule (write paths)**: reads (`td use` / `td k use` / `td k view`) and brand-new creations record `unverified: false`; modifying writes (`td save` incl. joint `knowledge_mutations` and `--fork-as`, `td merge`, `td k save`, `td k merge`, `--force-merge`) advance `unverified: false` **only** when the session's existing watermark matches the write's base (hop_id/rev_oid exact + `base_sha` via the `_cas_prefix` ≥12-hex prefix semantics; `--fork-as` checks the source topic and adds the sha check only when `base_hop` equals the source head), otherwise `unverified: true`. Once `unverified`, an entity keeps raising the pointer until a read command re-authenticates it — an unverified absorb-resend never clears its own pointer.
- **Recording**: runs after `store.exclusive_lock()` is released, fail-open, and ONLY when a session env var is present. **Dual-env rule**: only `OPENCODE_SESSION_ID` → recorded under `("opencode", …)`; only `TOPICDOCK_SESSION_ID` → under `(TOPICDOCK_CLIENT or "generic", …)`; **both** set (nested hosts in either direction) → recorded under **both** keys. Per-session `FileLock(<wm>.json.lock)` is bounded-blocking (retry ≤250ms at 10ms steps) — on budget exhaustion the write is skipped and `<state_dir>/recorder-metrics.json` (`{"v": 1, "skip_count": N, "last_skip_at": "…"}`) increments `skip_count` (visible via the advisory `td doctor sync_hook`, §7.3). Writes are atomic-unique (`<name>.<pid>.<uuid>.tmp` + `os.replace`) and **last-recorded-wins** under the per-session lock (cleanly absorbing `td undo` / rebuild / store replacement). Same-session `td k save` / `td k merge` refresh is strictly single-entry-scoped: only the written `k_uid`'s `known_bound_k` signature is rewritten on binding topics (never a whole-map DB recompute), and only the newly written `extends` edge's `src_k_uid` is appended to mounted targets' `known_extensions` — a sibling external change still fires its pointer.

### 10.2 Whitelist GC

Thresholds: mtime older than 30 days, or more than 200 watermark files (keep the newest 200 by mtime). Deletes only files matching `^[a-z0-9-]+-[0-9a-f]{16}\.json$` plus their companion `.lock` (orphaned `.lock` past 30 days); **never** touches `managed-hooks.json` / `recorder-metrics.json` or any other name. Runs in `topicdock_hook.py session-start`, `td doctor`, and the installer.

### 10.3 `managed-hooks.json`

`{"v": 1, "hooks": [{"client": "<name>", "config_path": "<abs>", "hook_script_path": "<abs>", "installed_at": "<UTC>"}]}` at `<state_dir>/managed-hooks.json` (or `<dest>/managed-hooks.json` under `--dest`). The installer maintains it fail-open (an OSError prints a note and never changes the install exit code; hook-less installs write no manifest). The engine reads it only for the advisory `td doctor sync_hook` report (§7.3); manifest absence or staleness never changes engine behavior.

### 10.4 Installer CLI (`scripts/install.py` / `scripts/install.sh`)

`adapters/ADAPTER_REGISTRY` is the single source of truth for the 6 clients (`claude`, `opencode`, `cursor`, `codex`, `trae`, `trae-cn`); `install.sh` delegates everything to `install.py` and contains zero hardcoded client tables. Exit codes: 0 success, 1 install failure, 2 usage error / nothing detected.

| Flag | Meaning |
|---|---|
| `--client <name>\|<comma list>\|auto\|all` | `auto` = every host-detected adapter (exit 2 when none detected); `all` = all 6; a comma list (e.g. `opencode,cursor,trae`) installs exactly those |
| `--with-hooks` / `--no-hooks` | Hook-wiring consent for explicit installs (default: wire hooks; giving both → usage error) |
| `--upgrade-only` | Bare upgrade preserving the existing hook state — never silently wires hooks into a hook-less install; prints the `--with-hooks` hint when hooks could be added |
| `--list-clients` / `--detect-installed` / `--detect-available` | Registry listing / TopicDock-installed clients / host-available clients (`install.sh` passes them through) |
| `--verify` | Runs `td doctor` against every installed engine copy in an isolated verification env (HOME / `XDG_STATE_HOME` / `TOPICDOCK_WATERMARK_DIR` redirected, session env scrubbed) |
| `--dest <dir>` | Full redirection: skills `<dest>/topicdock/scripts/{topicdock.py,topicdock_hook.py}`, command files `<dest>/<client>/commands/`, shared rules `<dest>/rules/{AGENTS.md,CLAUDE.md,topicdock.md}` (the real cwd is never touched), TRAE hooks `<dest>/<client>/hooks.json`, OpenCode plugin `<dest>/opencode/plugins/topicdock/`, per-client lifecycle markers `<dest>/<client>/.topicdock-installed`, manifest `<dest>/managed-hooks.json`; real HOME untouched, no global store init |
| `--uninstall` | Symmetric reverse cleanup; shared rule groups are probed before removal |

- **Shared rule groups**: `agents_md` (`<cwd>/AGENTS.md`, shared by `opencode`/`cursor`/`codex`) and `trae_rules` (`<cwd>/.trae/rules/topicdock.md`, shared by `trae`/`trae-cn`) — uninstalling one member keeps the file while a peer remains.
- **TRAE `hooks.json`**: `hooks.<Event>` is an array of hook **groups**; every group is `{matcher?, hooks: [{type: "command", command, timeout?}]}` with a non-empty nested `hooks` array (TRAE's documented format). The installer writes `SessionStart` + `UserPromptSubmit` command items inside their own group, with argv-only quoting, `--managed-by topicdock`, and the `; exit 0` tail. Re-running is an idempotent merge that replaces only TopicDock-managed items (migrating any legacy flat managed entry into the group form) and preserves foreign groups, group-level fields, foreign items, and other top-level keys; uninstall removes managed items and prunes groups/events left empty. An invalid existing JSON file is never overwritten (the hook step is skipped with a note).
- **Hook launcher safety**: the installed command ends with `; exit 0` (POSIX `shlex.quote` / PowerShell `& '<py>' '<hook>' …`), so a deleted script or missing interpreter can never block a prompt.
- **OpenCode V2 plugin**: `~/.config/opencode/plugins/topicdock/` receives the thin plugin (`index.js` + `package.json`) plus `plugin-config.json` recording the installed absolute `python_bin` and `hook_script`; `opencode.jsonc` is never edited.
