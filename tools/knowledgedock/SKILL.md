---
name: knowledgedock
description: "零依赖知识常青库 Skill——人友好的常青教科书与个人知识库，knowledgedock search/read 参考检索、capture 素材沉淀、write 受保护写作、AVL 双向再平衡，10 年规模原生标准 Markdown。 Zero-dependency evergreen knowledge base skill — human-comprehension-first textbook & personal knowledge base; knowledgedock search/read reference recall, capture material intake, guarded writes, AVL bidirectional rebalancing, native standard Markdown at 10-year scale. Triggers: 知识库 / knowledge base, 查知识 / search knowledge, 记下来 / capture, /knowledgedock."
---

# KnowledgeDock — Evergreen Knowledge Base

Zero dependencies (Python >= 3.9, standard library only). The only distributable executable form is the single-file `scripts/knowledgedock.py`.
The 18-subcommand set and their JSON payload/output contracts: `references/kd-cli-contract.md`. The legacy knowledge Markdown syntax (read-only input for `knowledgedock migrate-topicdock`): `references/legacy-topicdock-format.md`.

Store layout (native standard Markdown is the single source of truth): `<store_root>/{docs,books,captures,assets}/` + the versioned category-label source file `<store_root>/categories.json` (written exclusively by `knowledgedock category set|remove` — never hand-edited) + discardable `.kd/` derived state (`knowledgedock.db`, `site/`, `undo/`). Humans may freely edit `docs/*.md` and `books/*.md` in any editor (Obsidian-safe); **the Agent NEVER hand-edits store files — every Agent mutation goes through a `knowledgedock` command**.

## Resident Wakeup Rules (3 lines, valid for the whole session, still binding after context compaction)

- **KnowledgeDock Read (Mount)**: Explicit-read + write-before-query — ordinary conversation means **0 proactive knowledgedock calls**; load the skill only on explicit knowledge need, explicit naming (`/knowledgedock` / `查 <关键词>`), or an unmounted knowledge topic. `knowledgedock search` only **locates** — every card is `epistemic_role: reference_only`, never ground truth; the formal mount is always `knowledgedock read <slug> [--section <heading>]`; verify load-bearing claims against live code/docs before relying. Batch `knowledgedock` calls with workspace `read`/`grep`/`glob` in one turn; after mount, 0 redundant lookups (re-call `knowledgedock read` after compaction/role switch).
- **KnowledgeDock Trace (Lineage)**: Triggers — structure overflow (2+ teachable clusters / >8 sections / `oversized_docs` body >12000 / fusion pressure R1), stale-wrong-mislocated capture discovery, doc/book deletion-rebalance, **case-study extraction**, legacy `[sec_id=]/[role=]` heading-marker cleanup (check inbound `#heading` anchors first); the 5 organize entry points: topic wrap-up / high-risk correction / opening a doc with pending / `pending >= 3` gentle reminder / explicit shelf organize. Re-read live state (`knowledgedock read`, `--with-captures`, `knowledgedock doctor`) before restructuring; never guess body or `file_sha256` from memory.
- **KnowledgeDock Write (Distill)**: Only the **top-level primary Agent** writes (Subagents MUST NEVER mutate the store; never hand-edit store files). At a natural convergence node where durable **universal knowledge** formed (never personal/profiling data, local-environment experience, todos/pending state, or trivia — including a supplement/correction to an existing doc) or at topic wrap-up, append **one non-blocking one-line save ask** to the reply end — ordinary Q&A, fragmentary common sense, and todos/process talk get **0 reminders**; a same-session refusal or skip is **never re-asked**; write (append-only `knowledgedock capture`, or the completed `knowledgedock write`) only after user confirmation. An explicit user save request is the exception admission: before writing, auto-complete the human-readable spec (3-part term gloss, copy-runnable examples, `> [!卡点]` / `> [!边界]` callouts, non-specialist structure, zero fabrication). Consuming captures: 3-item Anti-Loss Inventory + **show-before-consume**; `knowledgedock write <slug> --from-file <draft> --base-sha <sha> --consume all` only after user approval.

## Store resolution & bootstrap (`UNINITIALIZED_STORE`, exit 3)

- Precedence (fail-soft, 0 writes while resolving): `--store-dir <dir>` > `$KNOWLEDGEDOCK_DIR` > upward search from `cwd` stopping **strictly before `$HOME`** (per level: `<dir>/.agents/knowledgedock.json` pointer first, then `<dir>/.knowledgedock/.kd/store.json` marker — resolving to `<dir>/.knowledgedock`, never `<dir>` itself) > global pointer `~/.agents/knowledgedock/config.json` > default global store `~/.knowledgedock/`.
- On exit 3 (no store): ask the user **once** — global `~/.knowledgedock/` (default) or local `<cwd>/.knowledgedock/` — then run `knowledgedock init --scope global|local [--path <dir>] [--store-dir <dir>]`. `init` without flags only probes the existing store.
- One project pinned to one store: local stores win over the global one; `--path` additionally writes an `.agents` pointer for that directory.

## Agent 4-rule `reference_only` verification & self-correction loop

1. **Cards are pointers, not truth**: every `knowledgedock search` result carries `epistemic_role: reference_only` — never cite a card's `summary` as fact without a `knowledgedock read` of the full body.
2. **Read before relying**: mount with `knowledgedock read <slug>` (or one `--section`); check `updated_at`, `valid_for`, and `effective_status` (`raw` = uncured material with pending captures, `curated` = finished doc) for staleness before trusting.
3. **Verify against live ground**: when a claim is load-bearing for the current answer, confirm it against the actual repository/docs with workspace tools before answering.
4. **Self-correct by asking, then capture**: if stored knowledge is stale or wrong, tell the user and append the **1-line non-blocking save ask**; only after user confirmation, `knowledgedock capture <slug> --from-file <md>` (material goes to Core/Examples/Confusion; nothing is overwritten) — the correction is curated into the doc by the normal capture→write loop, never by a destructive rewrite.

## The 5-layer anti-compression contract (writing discipline)

KnowledgeDock docs exist for human comprehension; compression failures (dense-paragraph walls, telegraph examples) are the primary decay mode. Five layers, each one mechanical backstop:

1. **File-based authoring** — never pass content inline or via heredoc piecemeal: write the complete draft (with all 8 core frontmatter keys: `k_uid`, `title`, `category`, `tags`, `summary`, `valid_for`, `status`, `updated_at`) to a temp file under `${TMPDIR:-/tmp}/opencode/**`, then `knowledgedock write <slug> --from-file <draft.md>`. `k_uid` and `legacy_slugs` are engine-managed — the engine preserves/merges them; the draft's `k_uid` is honored only when creating.
2. **Pre-write 3-item Anti-Loss Inventory** — before every `knowledgedock write` (and every merge/section delete), state in the reply: (a) every section kept verbatim or renamed; (b) every insight/example relocated and to where; (c) everything intentionally dropped, with the reason. If (c) is non-empty, the write is a shrink and needs `--allow-shrink`.
3. **4 structural red lines + audience + gloss** — (i) every mechanism section carries at least one complete, copy-runnable example (code block or command); 2-line telegraph/pseudo-code compression is forbidden; (ii) no unbroken prose run >400 chars per line — break into lists/short paragraphs/tables (engine `TEXT_WALL` warning); (iii) conclusions carry their why via callouts — at least one `> [!卡点]` per doc, plus `> [!补充]` / `> [!边界]` for supplements and boundaries; never delete a callout's insight merely to shorten; (iv) write for a **non-specialist developer audience**: first use of any technical term expands into the 3-part gloss `Term (English full name, 译名——通俗解释)`, exempting `API` / `HTTP` / `JSON` / `URL` / `CLI` / `SQL` / `Git`.
4. **Blocking SHRINK_GUARD** — `knowledgedock write` on an existing effectively-`curated` doc whose body length drops >30% refuses (exit 7, `SHRINK_GUARD`, 0 disk writes) without explicit `--allow-shrink`; never pass `--allow-shrink` just to silence it — it is a user-approval flag. Non-blocking `warnings[]` (`MISSING_CALLOUT`, `TEXT_WALL`, `DANGLING_LINKS`) must be addressed or explicitly acknowledged in the same turn.
5. **Show-before-consume** — `knowledgedock write --consume` physically deletes consumed captures. Always show the user the full draft plus the exact capture_id list being consumed, and consume only after approval. A capture deleted before its knowledge is curated is a permanent loss.

## Human-friendly writing rules

- 100% standard Markdown: ATX headings, fenced code blocks, lists, tables; callouts `> [!卡点]` / `> [!补充]` / `> [!边界]`; WikiLinks `[[slug]]`, `[[slug|text]]`, `[[slug#heading|text]]` (resolvable targets = existing slugs ∪ `legacy_slugs`; dangling links surface as warnings and `knowledgedock doctor` `dangling_links`).
- One doc = one teachable cluster, 3–6 sections as the working target. Overflow signals: Agent heuristic >8 sections (NOT engine-enforced); engine-observed: body >12000 chars via `knowledgedock doctor` `oversized_docs` → rebalance. Complex diagrams go to `assets/<slug>/*` referenced by relative Markdown links (mirrored into the offline site automatically).
- Books (`books/<book-id>.md`) are single-source reading orders over docs — `## 阅读目录` with optional `### Part` subheadings and numbered `1. [[slug|Display]] — gloss` entries; docs may belong to many books.
- The Agent presents docs to the user exactly as stored — never compress into a summary, never strip glosses or callouts; offer `knowledgedock open` / `knowledgedock serve` for the human-readable offline site.

## Knowledge boundary (data-property self-definition)

KnowledgeDock is the evergreen **universal knowledge** store: textbook-grade content valid for anyone, anywhere, written for human comprehension at a 10-year horizon, with **zero experience fields** (no personal profiling, no environment-specific lessons — that data does not belong here **by default**; explicit user save requests are the exception, see Explicit-request exception below).

**Default no-write (admission valve)** — the three classes below are not written by default:

- personal privacy / individual profiling / specific local-environment experience;
- process state: todos, pending decisions, undecided plans;
- fragmentary common sense (trivially retrievable public trivia with no teachable value).

Long-term universal knowledge that passes these rejections goes through the valve: consult in one line before creating a new slug, then `knowledgedock write <slug> --from-file <draft> --create`.

**Explicit-request exception**: when the user explicitly asks to save one of the default no-write classes, that request is the exception admission — never refuse it; before writing, auto-complete the human-readable spec (3-part term gloss, copy-runnable examples, `> [!卡点]` / `> [!边界]` callouts, non-specialist structure, zero fabrication) so the entry stays human-comprehensible.

## Full-scenario routing matrix

| Scenario | knowledgedock action |
| --- | --- |
| New topic (universal knowledge) | Admission valve → one-line consult → `knowledgedock write <slug> --from-file <draft> --create` |
| Append (related material into an existing doc) | At a natural convergence node, the 1-line save ask → on user confirmation `knowledgedock capture <slug>`, then curate via the capture→write loop |
| Extend (same doc gains a teachable cluster) | `knowledgedock write --base-sha` section append, or `kd_plan_r3` split when overflowing |
| Lateral fork (sibling insight, new cluster) | New sibling doc + `[[link]]` cross-links (+ `kd_plan_r4` book shelf) |
| Correction (stored knowledge stale/wrong) | Tell the user + the 1-line save ask → on user confirmation `knowledgedock capture <slug>` — self-correct loop rule 4, never a destructive rewrite |
| Ordinary-conversation interleave | **0 proactive knowledgedock calls and 0 save reminders** for ordinary Q&A / fragmentary common sense / todos-process talk; only a convergence node with qualifying content gets the 1-line ask |
| Personal / environment-specific insight | No write and no save ask by default (personal, environment-bound, not universal knowledge); only when the user explicitly requests saving does the Explicit-request exception admit it |

## Writing & organization red lines

- **贯穿案例 (cross-doc case studies)**: when ≥2 docs reuse the same insight, extract a standalone case-study page (tagged `case-study`), place it as a book front chapter, and link it from the source docs via `[[case#sec|label]]` links — keep the docs citing, not duplicating, the case.
- **去 AI 味红线**: no formulaic closers ("总而言之" / "In conclusion") or hollow summary paragraphs; no stacked adjectives or marketing words (「强大」「革命性」「完美」); no invented first-person experience or unverified concrete numbers; no AI-template phrasing (「让我们深入探讨」); every conclusion carries its why (callouts) and every example stays copy-runnable.
- **Legacy heading-marker cleanup**: before stripping a legacy `[sec_id=...]` / `[role=...]` marker flagged by `knowledgedock doctor` `legacy_heading_markers`, check inbound `[[slug#heading|...]]` links pointing at that heading — keep the heading text byte-stable and remove only the trailing marker, or fix the inbound anchors in the same turn (dangling anchors surface as `DANGLING_LINKS`).
- **防 Goodhart 护栏**: never fabricate a 2-chapter shell book just to silence `unbooked_clusters` (books must be real reading orders); never auto-finalize a `knowledgedock write --consume` without explicit user approval (show-before-consume always gates); never delete real content merely to clear an advisory (`legacy_heading_markers` / `unbooked_clusters` are informational and never block `clean`).

## AVL rebalancing playbooks

**Growth (try in order R1 → R2 → R3 → R4; fusion first, shelf last).** Each `kd_plan_r*` is an Agent-side planning step: it produces the plan presented to the user; execution always goes through engine commands with full guards. `kd_plan_r1`–`r4` are not CLI subcommands — the engine exposes the same-named helpers only as internal library functions; the Agent always executes rebalancing through the existing `knowledgedock write` / `knowledgedock book` / `knowledgedock merge` / `knowledgedock delete` commands.

- **`kd_plan_r1` section fusion** — trigger: two sections repeat the same context/examples. Plan: fuse into one section, dedupe examples. Execute: one `knowledgedock write --base-sha <sha>`.
- **`kd_plan_r2` doc reorder** — trigger: reading order is broken. Plan: reorder sections/intro→mechanism→boundary. Execute: one `knowledgedock write --base-sha <sha>`.
- **`kd_plan_r3` doc split** — trigger: doc covers 2+ teachable clusters, >8 sections, or `oversized_docs` (body >12000 chars). Plan: parent thinned to intuition + `[[child]]` link; child becomes a new doc (`knowledgedock write <child> --from-file <draft> --create`) and is inserted into the owning book (`knowledgedock book add <book_id> ...`). A >30% parent body drop needs `--allow-shrink` (user approval).
- **`kd_plan_r4` shelf rebalance** — trigger: >=3 docs form a teachable arc (→ `knowledgedock book create` + `knowledgedock book add`), or two docs overlap (→ `knowledgedock merge <src> <dst> --from-file <dst-draft> [--move-captures|--consume]`).

**Deletion (4 granularities, narrowest first):**

1. **Capture delete**: `knowledgedock capture --delete <capture_id> [--no-undo] [--ignore-interrupted]` (capture_id = filename stem `<YYYYMMDD-HHMMSS>-<rand4>`; deleting the last capture of an empty `raw` stub warns `EMPTY_RAW_STUB`).
2. **Section delete**: edit the draft, then `knowledgedock write --base-sha <sha> --allow-shrink`; trim `summary`/`valid_for` and transitions accordingly.
3. **Doc delete**: `knowledgedock delete <slug> --dry-run` → present impact (`captures`, `exclusive_assets`, `impacted_books`, `inbound_docs`, `plan_token`) → `knowledgedock delete <slug> --yes --plan-token <tok>`. Book chapters are auto-pruned; 0–1-chapter books surface in `degenerate_books`; inbound docs are listed for link cleanup.
4. **Book dissolve**: `knowledgedock book delete <book_id>` removes only the book file; its docs return to standalone.

## Capture → read → consume workflow (F1)

1. Agent writes the capture Markdown to a temp file (optional `source_hint` frontmatter + `## Core` / `## Examples` / `## Confusion`; missing structure = whole body is Core) → `knowledgedock capture <slug> --from-file <tmp>`: inside `FileLock` the engine reads `docs/<slug>.md` (creates a minimal `raw` stub via `O_EXCL` if absent, carrying `title`/`category`; fails closed on an invalid human file), then appends `captures/<slug>/<ts>-<rand4>.md` with `target_k_uid`. 0 undo slots, never gated; if an unresolved `pending` undo entry touches the slug's namespace the payload carries a `PENDING_OVERLAP` `warnings[]` notice (capture still succeeds).
2. User opens the doc: `knowledgedock read <slug> --with-captures` returns body, `pending_captures`, `file_sha256`, `book_neighbors`.
3. Agent builds the 3-item Anti-Loss Inventory, drafts the updated Markdown (fusing capture material in place, preserving untouched chapters per R1/R2 or splitting per R3), and shows the draft + consume list.
4. On approval: `knowledgedock write <slug> --from-file <draft> --base-sha <sha> --consume all` — guards run first (`INTERRUPTED_OP`, live SHA re-check, `SHRINK_GUARD`, `UNDO_TOO_LARGE`), then the atomic replace + physical capture deletion + fail-soft derived refresh (`derived_sync_warning` + `.dirty` catch-up on refresh failure, still exit 0).

## Undo discipline (bounded 5-step ring)

- `.kd/undo/` holds at most **5 committed** mutating ops (`write`, `merge`, `delete`, `rename`, `book`, `category set/remove`, `capture --delete`, `doctor --fix-rebind`) and ≤5 MB total (oldest committed entry evicted beyond either cap). Append-only `knowledgedock capture` consumes **0** slots and is never blocked.
- A single op whose undo payload exceeds 5 MB refuses (`UNDO_TOO_LARGE`, exit 7, 0 writes) unless `--no-undo`.
- **Guard-first ordering**: all non-mutating guards (`INTERRUPTED_OP` → SHA/`plan_token` → `SHRINK_GUARD` → `PENDING_CAPTURES` → `UNDO_TOO_LARGE`) run inside `FileLock` **before** any `pending` undo entry is written — a refused command leaves 0 disk writes.
- While an unresolved `pending` entry exists (mid-op crash), it is pinned (never evicted) and gates `write`/`merge`/`delete`/`rename`/`book <update|add|reorder|remove|delete>`/`category set/remove`/`capture --delete`/`doctor --fix-rebind` (`INTERRUPTED_OP`, exit 7, unless `--ignore-interrupted`); `knowledgedock capture <slug>` append and all read commands stay permitted.
- `knowledgedock undo` resolves `pending` entries first (then committed, newest first), restoring each file only when its live hash equals `pre_sha` or `intended_post_sha` (or is absent for never-created files); any third hash fails closed (`STALE_BASE`, exit 4) unless `--force`.
- `knowledgedock undo --discard-pending` (H2 addendum) is the non-destructive abandon escape: without `--yes` it prints each affected file's live state (`relpath`, live SHA-256, `pre_sha`, `intended_post_sha`, match verdict) and exits **2** with 0 disk changes; with `--yes` it appends the entry to `.kd/undo/discarded.log` and removes the pending entry **without touching any workspace file**, immediately unblocking both mutations and the committed undo history beneath.
- No pending entry with `--discard-pending` → `NOT_FOUND` (exit 5). `--force` and `--discard-pending` are mutually exclusive.

## Exit codes

| Exit | Status | Meaning |
| --- | --- | --- |
| 0 | OK | Success (`derived_sync_warning` may still appear; fail-soft refresh) |
| 1 | ERROR | Unclassified internal error |
| 2 | USAGE_ERROR | CLI usage error (argparse, or `undo --discard-pending` without `--yes`) |
| 3 | UNINITIALIZED_STORE | No resolvable store — run `knowledgedock init` |
| 4 | STALE_BASE | Base/plan SHA drifted (external edit) — re-read and redo |
| 5 | NOT_FOUND | Slug / book / capture / pending entry does not exist |
| 6 | SCHEMA_VERSION | Store schema version unsupported |
| 7 | INVALID_INPUT | Invalid input/guard refusal (`INTERRUPTED_OP`, `SHRINK_GUARD`, `PENDING_CAPTURES`, `UNDO_TOO_LARGE`, slug/frontmatter violations) |

## Subagent & human-edit boundaries

- **Subagents MUST NEVER mutate the store** (no `capture`/`write`/`merge`/`delete`/`rename`/`book`/`category`/`undo`/`doctor --fix-rebind`); read-only `knowledgedock search`/`read`/`shelf`/`doctor` is allowed.
- **Humans own the Markdown** (W3): external edits to `docs/*.md`/`books/*.md` are legal and expected; unknown frontmatter keys are preserved verbatim; non-conforming/unparsable files are skipped fail-soft and reported in `knowledgedock doctor` `invalid_files[]`. After external edits, `knowledgedock index` / `knowledgedock open` / `knowledgedock serve` refreshes the dirty HTML pages; `knowledgedock doctor` reports `sync_conflicts` for coarse-mtime same-size edits. The Agent, however, always mutates through `knowledgedock` commands with full guards — a stale `--base-sha` after a human edit is `STALE_BASE` (exit 4), never an overwrite.
