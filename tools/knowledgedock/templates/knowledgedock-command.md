---
description: "KnowledgeDock knowledge-base entry — with no arguments, show the shelf and guide capture/read/write; with an argument, search, read, capture into, or manage knowledge docs. Keywords: knowledge / 知识库, search <kw> / 搜 <关键词>, read <slug> / 看 <slug>, capture <slug> / 记 <slug>, write / 写, book / 书, delete / 删, undo / 撤销, doctor / 诊断."
---
<!-- knowledgedock:command-managed -->

# /knowledgedock: KnowledgeDock Knowledge Base

The user invoked the `/knowledgedock` command; the text appended after the command is: $ARGUMENTS

Every Agent mutation goes through a `kd` command with its guards — never hand-edit store Markdown. Full contract: the `knowledgedock` skill's `references/kd-cli-contract.md`.

## 1. Check the arguments first

- **No appended arguments** — shelf overview: call `kd shelf` and present the grouped doc list (columns: slug | title | category | status | pending). Below the list, in natural language: "Reply `看 <slug>` to read a doc in full, `搜 <关键词>` to search, or `记 <slug>` to capture new material into a doc." If `kd shelf` reports exit 3 (`UNINITIALIZED_STORE`), ask once whether to build the global `~/.knowledgedock/` or a local `<cwd>/.knowledgedock/` store, then run `kd init --scope global|local` and re-list.
- **`搜 <关键词...>`** — knowledge search: call `kd search <kw...> [--tier all|partial|any]`, present the Top ≤5 cards as pointers only (`epistemic_role: reference_only` — never ground truth), then verify load-bearing claims via `kd read` and live code/docs before answering; on stale/wrong stored knowledge, offer `记 <slug>` capture of the correction.
- **`看 <slug|index>`** — whole-doc read: call `kd read <slug>` (or `kd read index` for the shelf list); present the full body exactly as stored — never compress into a summary, never strip glosses or callouts; if pending captures exist, offer to review them (`kd read <slug> --with-captures`) and curate.
- **`看 <slug> <小节>`** — single-section read: `kd read <slug> --section <heading>`.
- **`记 <slug>`** — capture (append-only, 0 undo slots, never gated): draft the capture Markdown (Core / Examples / Confusion) to a temp file, then `kd capture <slug> --from-file <tmp> [--title <t>] [--category <c>]`; a missing doc gets a `raw` stub automatically. Heed any `PENDING_OVERLAP` warning (resolve the stuck pending entry first via `kd undo` or `kd undo --discard-pending --yes`) — capture still succeeds.
- **`写 <slug>`** — guarded write/consume: require either `--create` (new doc) or the doc's current `--base-sha` (from `kd read`); build the 3-item Anti-Loss Inventory, present the full draft + consumed capture list, and run `kd write <slug> --from-file <draft> --base-sha <sha> [--consume all|<ids>]` only after user approval. `SHRINK_GUARD` (body drop >30%) is a user-approval flag (`--allow-shrink`), never silently bypassed; address `MISSING_CALLOUT` / `TEXT_WALL` / `DANGLING_LINKS` warnings before or in the same turn.
- **`书 <id>` / `book <create|update|add|reorder|remove|delete> <id>`** — book management: `create` uses `--from-file` (O_EXCL); edits use `--base-sha` or `--dry-run` → `--yes --plan-token <tok>`.
- **`类 <category> [<label>]` / `category list|set|remove`** — category label management: `list` is read-only; `set <category> <label>` writes `<store_root>/categories.json` through the guard-first undo ring (`--no-undo` / `--ignore-interrupted` as for other mutations); `remove <category>` drops a key (missing key exits 5). Corrupt JSON exits 7 / unsupported `schema_version` exits 6 with 0 writes — run `kd doctor` and fix or restore `categories.json` rather than overwriting.
- **`改 <old> <new>`** — rename: `kd rename <old> <new> --dry-run` → present impact → `kd rename <old> <new> --yes --plan-token <tok>`.
- **`合 <src> <dst>`** — merge: `kd merge <src> <dst> --from-file <dst-draft> --dry-run [--move-captures|--consume]` → present → apply with `--yes --plan-token <tok>`. Without `--move-captures`/`--consume`, src captures block the merge (`PENDING_CAPTURES`, exit 7).
- **`删 <slug>`** — doc delete: `kd delete <slug> --dry-run` and show the impact (captures, exclusive assets, impacted/pruned/degenerate books, inbound docs); execute `kd delete <slug> --yes --plan-token <tok>` only after the user explicitly confirms. Section deletion instead goes through `kd write ... --allow-shrink`; capture deletion is `kd capture --delete <capture_id>`.
- **`撤销`** — undo: plain `kd undo` (resolves a stuck `pending` entry first, then committed newest-first); on `STALE_BASE` re-read before `--force`; to abandon a stuck pending entry non-destructively, `kd undo --discard-pending` shows the preview and exits 2 — run `kd undo --discard-pending --yes` only after explicit user consent.
- **`诊断`** — diagnostics: `kd doctor` (read-only). Orphan captures matched by `target_k_uid` can be re-bound via `kd doctor --fix-rebind --dry-run` → `--yes --plan-token <tok>` after user confirmation.
- **`开 [slug]`** — open the offline site: `kd open [slug]` (flushes derived index/site first).
- **`服务`** — live server: `kd serve [--port 8765] [--lan]` (loopback-only by default; when the store has pending captures the `--lan` banner prints a visible hint that LAN visitors can see the un-curated pending-captures preview; `--lan` requires the user's explicit request).
- **`导出 (--book <id> | --site [--include-pending] | --zip) --out <path>`** — export exactly one mode per call; `--site` strips the pending-captures preview and capture-exclusive media by default, and `--include-pending` (site-only) keeps the local preview as-is.
- **`迁移 <legacy_knowledge_dir>`** — one-shot legacy migration: `kd migrate-topicdock --from <dir> [--mark-raw <slugs>] [--books-from-extends | --book <id:title:slugs>] [--ignore-pending]` (source stays read-only).
- **`索引 [--rebuild]`** — derived index/site sync: `kd index [--rebuild]`.

## 2. After every mutating command

Echo the engine's returned state in one line (slug/`file_sha256` after `write`, `capture_id` after `capture`, `undo_entry_id`/`undo_state` after guarded mutations) and surface any `warnings[]` or `derived_sync_warning` verbatim before continuing.
