# `knowledgedock` CLI Contract (schema_version: 1)

Ground truth = the engine (`tools/knowledgedock/engine/`). Every `--json` output is a single JSON object carrying `"schema_version": 1`; keys are sorted and Unicode is emitted raw (`ensure_ascii=False`). Human (non-`--json`) output is a narrow-terminal short-line layout of the same payload. `argparse` usage errors exit **2** natively. All mutating commands emit one `--json` payload per invocation except `knowledgedock serve`, which prints its start line then blocks.

**Store layout:** `<store_root>/` holds the Markdown SSOT (`docs/*.md`, `books/*.md`, `captures/<slug>/<capture_id>.md`, `assets/<slug>/**`), the versioned category-label store `<store_root>/categories.json` (`{"schema_version": 1, "labels": {"<cat_slug>": "<label>"}}`, source file — not in `.gitignore`, written exclusively by `knowledgedock category set|remove`), and discardable derived state in `.kd/` (`store.json`, `knowledgedock.db`, `site/`, `undo/`, `.lock`).

## 1. Flags

**Global flag (accepted at BOTH positions — top level and on every subcommand):**

| Flag | Effect |
| --- | --- |
| `--store-dir <dir>` | Explicit store root (overrides `$KNOWLEDGEDOCK_DIR` and upward resolution) |

**Per-subcommand flag:** every subcommand accepts `--json` (JSON output mode); the top-level parser does **not** accept `--json` — always write `knowledgedock <subcommand> --json ...`, never `knowledgedock --json <subcommand>` (the latter is an argparse usage error, exit 2).

## 2. Store resolution precedence (fail-soft, 0 writes while resolving)

1. `--store-dir <dir>` (explicit, either position);
2. `$KNOWLEDGEDOCK_DIR` (store root);
3. Upward search from `cwd`, **stopping strictly before `$HOME`** (never probing `$HOME` itself): per level, `<dir>/.agents/knowledgedock.json` pointer first, then `<dir>/.knowledgedock/.kd/store.json` marker — a marker hit resolves to `<dir>/.knowledgedock`, never `<dir>`;
4. Global pointer `~/.agents/knowledgedock/config.json`;
5. Default global store `~/.knowledgedock/` (marker must exist).

Miss everywhere → `UNINITIALIZED_STORE` (exit 3).

## 3. Exit codes

| Exit | Status | Raised by |
| --- | --- | --- |
| 0 | `OK` | Success (fail-soft `derived_sync_warning` still exits 0) |
| 1 | `ERROR` | Unclassified engine error |
| 2 | `USAGE_ERROR` | Bad CLI usage; `undo --discard-pending` without `--yes` |
| 3 | `UNINITIALIZED_STORE` | No resolvable store |
| 4 | `STALE_BASE` | Live SHA/plan-token drift (`SHA_PLAN` guard; external edit), stale rename target, plan-token target-set mismatch, undo third-hash |
| 5 | `NOT_FOUND` | Missing doc/book/capture/pending entry/category label key (`category remove`) |
| 6 | `SCHEMA_VERSION` | Store schema version unsupported (`categories.json` `schema_version != 1`) |
| 7 | `INVALID_INPUT` | Invalid input or guard refusal: `INTERRUPTED_OP`, `SHRINK_GUARD`, `PENDING_CAPTURES`, `UNDO_TOO_LARGE`, slug/category/category-label/capture_id/frontmatter violations, corrupt `categories.json` JSON/schema |

Guard refusals carry a structured `code` in the error text; **guard-first ordering** (all inside `FileLock`, before any `pending` undo entry is written — refused commands leave 0 disk writes): `INTERRUPTED_OP` → `SHA_PLAN` → `SHRINK_GUARD` → `PENDING_CAPTURES` → `UNDO_TOO_LARGE`.

## 4. Undo ring & pending semantics

- Location `<store>/.kd/undo/<entry_id>.json` (entry_id = 16-digit microsecond timestamp + 4 hex chars; filename order = creation order). Entry: `entry_id`, `op`, `created_at`, `state` (`pending`/`committed`), `files` = `{relpath: {pre_sha, intended_post_sha, pre_bytes}}`, `created_paths`.
- Ring caps: ≤ **5 committed** entries and ≤ **5 MB** total (`KD_UNDO_MAX_BYTES = 5*1024*1024`); oldest committed entry evicted beyond either cap. `pending` entries are **pinned** (exempt from eviction). A single op whose prospective committed payload exceeds 5 MB refuses `UNDO_TOO_LARGE` (exit 7) unless `--no-undo`.
- `pending` gating (`INTERRUPTED_OP`, exit 7, unless `--ignore-interrupted`): `write`, `merge`, `delete`, `rename`, `book <update|add|reorder|remove|delete>`, `capture --delete`, `doctor --fix-rebind`, `category set`, `category remove`. NOT gated (always permitted): `capture <slug>` append, `book create` (O_EXCL), `category list` (read-only; still fail-closed exit 7/6 on corrupt/high-version `categories.json`), `index`, `read`, `search`, `shelf`, `doctor` (read-only), `open`, `serve`, `export`, `undo`.
- `knowledgedock undo` (no mode flag): resolves `pending` entries first, then committed newest-first; each file restored only when live hash == `pre_sha` or `intended_post_sha` (or absent for never-created files); else `STALE_BASE` exit 4 unless `--force`. Payload: `resolved[]` (`{entry_id, from_state, op}`), per-entry `files[]` rows `{relpath, kind}`, `undo_entry_id`, `undo_state`.
- `knowledgedock undo --discard-pending [--yes]` (H2 addendum): targets the **oldest** pending entry. Preview payload (both modes): `entry_id`, `op`, `created_at`, `files[]` rows `{relpath, match, live_sha256, pre_sha, intended_post_sha}`, `consent_required`, `discarded`, `remaining_pending`. Without `--yes`: status `USAGE_ERROR`, exit **2**, 0 disk changes, `hint` appended. With `--yes`: appends the entry to `.kd/undo/discarded.log` (JSON Lines) and unlinks it — **0 workspace file modifications**; adds `log_path`, `discarded: true`, `remaining_pending` decremented. No pending entry → `NOT_FOUND` (exit 5). `--force` + `--discard-pending` mutually exclusive (exit 2); `--yes` without `--discard-pending` (exit 2).

## 5. Subcommands (18)

Common success-payload keys: `schema_version`, `status: "OK"`, `store_root`. Mutating commands additionally return `undo_entry_id` / `undo_state`, and `derived_sync_warning` (fail-soft post-commit refresh; exit stays 0, `.kd/.dirty` persists for catch-up by `index`/`open`/`serve`).

### 5.1 `init [--scope global|local] [--path <dir>] [--store-dir <dir>]`
No flags → probe only: resolved store reports `store_root` + `source`; none/invalid → exit 3 with `hint`, `default_global: "~/.knowledgedock"`, `workspace_local`. `--scope local` initializes `<cwd>/.knowledgedock/`; `--scope global` initializes `~/.knowledgedock/` (idempotent — `already_initialized: true`, marker never rewritten; a corrupt/foreign marker fails closed exit 7). `--store-dir` overrides the scope default root. `--path <dir>` (requires `--scope`) additionally writes the pointer: `$HOME` → `~/.agents/knowledgedock/config.json`, otherwise `<dir>/.agents/knowledgedock.json`. Payload: `store_root`, `created`, `already_initialized`, `pointer`.

### 5.2 `index [--rebuild]`
Sole owner of derived DB + E2 site refresh. Without `--rebuild`: incremental sync of dirty/external edits; with: full cold rebuild of SQLite + site + media mirror. Payload: `mode`, counts `{docs, books, captures}` (each `{added, updated, removed, skipped_invalid}`), `dirty_cleared`, optional `site` summary, `derived_sync_warning`.

### 5.3 `search <kw...> [--category <c>] [--tier all|partial|any]`
Pure FTS5 (CJK unigrams on `title`/`tags`/`summary` + bigrams/len≤2 unigrams across all fields; 0 `LIKE` full-body scans). Payload: `epistemic_role: "reference_only"`, `query[]`, `tier`, `category`, `index_sync_deferred`, `results` (Top ≤5), `count`, `recall {token_count, all_terms, partial, any_term}`. Card: `kind` (`doc`|`book`|`capture`), `slug`, `title`, `category`, `updated_at`, `valid_for`, `status`, `pending_captures`, plus `tier`, `matched_terms`, `score`; capture cards add `capture_id`, `source_hint`, `target_slug`.

### 5.4 `shelf [--category <c>] [--status raw|curated]`
DB listing (cold-scan fallback when DB missing). Payload: `items[]` `{slug, title, category, tags, summary, valid_for, status(effective), pending_captures, updated_at}`, `books[]` `{book_id, title, category, summary, updated_at}`, `total`, `status_filter`, `index_sync_deferred`.

### 5.5 `read <slug|index> [--section <heading>] [--with-captures]`
Markdown SSOT read (body read live from disk; `file_sha256` = live file hash). Payload: `slug`, `k_uid`, `title`, `category`, `tags`, `summary`, `valid_for`, `doc_status`, `effective_status`, `pending_captures`, `updated_at`, `file_sha256`, `index_sync_deferred`, `body`, `book_neighbors[]`; `--section` narrows to one ATX heading section (adds `section`; miss → exit 5); `--with-captures` adds `captures[]` (full pending capture contents). `read index` returns the shelf payload plus `slug: "index"`, `is_index: true`.

### 5.6 `capture <slug> --from-file <md> [--title <t>] [--category <c>]` / `capture --delete <capture_id> [--no-undo] [--ignore-interrupted]`
**Append mode** (0 undo slots, never gated): inside `FileLock` reads `docs/<slug>.md` — absent → creates a minimal `raw` stub via `O_EXCL` (`created_stub: true`; default `category: general`); present with valid frontmatter → attaches with its `k_uid`; present with invalid frontmatter → fails closed exit 7 (human file untouched). Appends `captures/<slug>/<YYYYMMDD-HHMMSS>-<rand4>.md` (frontmatter `captured_at`, `target_slug`, `target_k_uid`, `source_hint` + Core/Examples/Confusion). **H1 warning-only semantics**: any unresolved pending undo entry whose file set intersects `<slug>`'s namespace (`docs/<slug>.md`, `captures/<slug>/**`, `assets/<slug>/**`) emits a `warnings[]` entry `PENDING_OVERLAP` `{code, entry_id, op, files, resolution_paths, message}` — **never refuses**; the capture still succeeds (`undo_slots_consumed: 0`). Payload: `slug`, `capture_id`, `relpath`, `captured_at`, `target_slug`, `target_k_uid`, `source_hint`, `doc_relpath`, `created_stub`, `doc_status`, `pending_captures`, `effective_status`, `warnings[]`.
**Delete mode** (`capture_id` = filename stem, located across all slug dirs; ambiguous hit → exit 7): guarded mutation (`INTERRUPTED_OP`, `UNDO_TOO_LARGE`; `--no-undo` / `--ignore-interrupted`), warns `EMPTY_RAW_STUB` when the doc becomes an empty `raw` stub; payload adds `undo_entry_id`, `undo_state`, `doc_exists`.

### 5.7 `write <slug> --from-file <md> (--base-sha <sha> | --create) [--consume <all|files>] [--allow-shrink] [--no-undo] [--ignore-interrupted]`
`--create` (target must not exist) and `--base-sha` are mutually exclusive; an existing-doc write without `--base-sha` exits 7. Engine-managed fields: `k_uid`/`legacy_slugs` preserved from the existing doc and merged from the draft; unknown frontmatter keys re-emitted verbatim. `--consume all|<capture_id,...>` physically deletes consumed captures + empty dir; consuming to 0 pending flips status to `curated`. **SHRINK_GUARD** (op-scoped, lock-in read-only): existing effectively-`curated` doc with `(old−new)*10 > old*3` body chars → exit 7, 0 disk writes, unless `--allow-shrink`. Non-blocking `warnings[]`: `MISSING_CALLOUT`, `TEXT_WALL` (`{lines}`), `DANGLING_LINKS` (`{targets}`; resolvable = existing slugs ∪ legacy_slugs), `LEGACY_HEADING_MARKERS` (`{headings}`; non-code-block ATX headings carrying a trailing legacy marker `[sec_id=...]` / `[role=...]`, fence-aware). Payload: `slug`, `relpath`, `created`, `k_uid`, `doc_status`, `effective_status`, `pending_captures`, `consumed_captures[]`, `file_sha256` (intended post SHA — the next write's `--base-sha`), `undo_entry_id`, `undo_state`, `warnings[]`.

### 5.8 `book <create|update|add|reorder|remove|delete> <book_id> [--from-file <md>] (--base-sha <sha> | --plan-token <tok>) [--dry-run] [--yes] [--no-undo] [--ignore-interrupted]`
`create`: `--from-file` required; `O_EXCL` create; skips ONLY the `INTERRUPTED_OP` gate (other guards + undo ring unchanged). `update|add|reorder|remove|delete`: credential is `--base-sha` (single-file) or `--yes --plan-token <tok>` (mutually exclusive; plan-token target set must be exactly `books/<book_id>.md`); `--dry-run` returns `plan_token` + `targets` without writing. Payload: `book_id`, `action`, `relpath`, `undo_entry_id`, `undo_state`.

### 5.9 `rename <old_slug> <new_slug> [--dry-run] [--yes --plan-token <tok>] [--no-undo] [--ignore-interrupted]`
Multi-file plan/apply: `--dry-run` → plan payload (`dry_run: true`, `plan_token`, `targets`, summary). Apply requires `--yes --plan-token`; per-file live SHA verified inside `FileLock` before any mutation (`STALE_BASE` exit 4; target slug already exists → exit 4). Relocates `captures/<old>/` + `assets/<old>/`, rewrites image links and `[[old]]` outside fenced code blocks / inline code spans (Mermaid `flowchart` `[[old]]` nodes stay clickable and are rewritten too), appends `old_slug` to `legacy_slugs`. Summary: `old_slug`, `new_slug`, `legacy_slugs`, `rewritten_docs[]`, `rewritten_books[]`, `rewritten_captures[]`, `moved_captures[]`, `moved_assets[]`.

### 5.10 `merge <src_slug> <dst_slug> --from-file <md> [--move-captures | --consume] [--dry-run] [--yes --plan-token <tok>] [--no-undo] [--ignore-interrupted]`
`--from-file` = dst's new content. **PENDING_CAPTURES guard**: with neither `--move-captures` nor `--consume`, src's unconsumed captures refuse (exit 7, dry-run and apply). `--move-captures` moves captures (updating `target_slug`/`target_k_uid`) & assets to dst; `--consume` deletes src captures after merge. Link rewrite semantics as rename (fence-aware, Mermaid-aware). Summary: `src_slug`, `dst_slug`, `legacy_slugs`, `moved_captures[]`, `consumed_captures[]`, `moved_assets[]`, `rewritten_docs[]`, `rewritten_books[]`, `rewritten_captures[]`.

### 5.11 `delete <slug|index> [--dry-run] [--yes --plan-token <tok>] [--no-undo] [--ignore-interrupted]`
Reserved name `index` is not deletable (exit 7, points to `knowledgedock index --rebuild`). `--dry-run` → plan payload + summary: `slug`, `doc_relpath`, `captures[]`, `exclusive_assets[]`, `left_assets[]` (assets still referenced by surviving files), `impacted_books[]`, `pruned_books[]` (chapter entry auto-pruned), `degenerate_books[]` (0–1 chapters left), `inbound_docs[]`. Apply removes doc + captures + exclusive assets, prunes book entries, and lists inbound docs for link cleanup.

### 5.12 `undo [--force | --discard-pending [--yes]]`
See §4. Payload of the resolve path: `resolved[]`, `undo_entry_id`, `undo_state`, per-entry `files[]`.

### 5.13 `doctor [--fix-rebind [--dry-run] [--yes --plan-token <tok>] [--no-undo] [--ignore-interrupted]]`
Read-only by default (no change lock, never gated, 0 writes). Report fields: `dangling_links[]` `{relpath, target}`, `orphan_captures[]` `{relpath, dir_slug, capture_id, target_slug, target_k_uid, suggested_slug}` (capture dir slug ≠ any doc; `suggested_slug` = unique `target_k_uid` match), `degenerate_books[]` `{book_id, chapters}`, `oversized_docs[]` `{slug, relpath, body_chars, threshold: 12000}`, `invalid_files[]` `{relpath, reason}` (includes corrupt / `schema_version != 1` `<store_root>/categories.json`), `interrupted_ops[]` (evaluated under `FileLock`: `{entry_id, op, created_at, files[]}`), `sync_conflicts[]` (coarse-mtime same-size external edits, full content SHA-256 recheck), `sync_conflicts_checked`, `sync_conflicts_unavailable`, `legacy_heading_markers[]` `{slug, relpath, headings[]}` (advisory: non-code-block ATX headings carrying a trailing legacy marker `[sec_id=...]` / `[sec_id=... · role=...]` / `[role=...]`, fence-aware scan), `unbooked_clusters[]` `{category, total_docs, unbooked_slugs[]}` (advisory: categories with `total_docs >= 3` and at least one doc absent from every book, membership resolved by canonical slug + `legacy_slugs`), `clean`. Both advisory fields are informational only and never change `clean`; a corrupt / high-version `categories.json` joins `invalid_files` and therefore sets `clean: false`. `--fix-rebind` = full guard-first multi-file mutation relocating unambiguous orphans to `captures/<suggested_slug>/`: `--dry-run` → plan_token + `relocations[]` `{new_slug, from_relpath, to_relpath, ...}`, `ambiguous_captures[]`, `unmatched_captures[]`; apply requires `--yes --plan-token`.

### 5.14 `open [slug]`
Flushes incremental index/site first, then opens `.kd/site/` (or `docs/<slug>.html`) in the default browser. Payload: `path`, `url`, `opened`, `dirty_cleared`, optional `slug`, `site`.

### 5.15 `serve [--port 8765] [--lan]`
Blocks until Ctrl-C. Binds `127.0.0.1` by default (`--port 0` = ephemeral; `--lan` binds `0.0.0.0` with a stderr banner; when the store holds any pending captures the `--lan` banner adds one visible non-blocking hint that LAN visitors can see the un-curated pending-captures preview). Security contract: strict `Host` header allowlist (`localhost`, `127.0.0.1`, `[::1]`, + detected LAN IPs only under `--lan`) → `403` otherwise (DNS-rebinding defense); 0 CORS headers; static serving confined to `.kd/site/`; `assets/media/**` served with `Content-Security-Policy: sandbox; default-src 'none'` + `X-Content-Type-Options: nosniff`; read-only parameterized `/api/search?q=` (FTS5). Start payload (with `--json`): `host`, `port`, `url`, `site_root`, `lan`, `lan_ips[]`, optional `site`, `derived_sync_warning`; then the process blocks (no second output).

### 5.16 `export (--book <book_id> | --site [--include-pending] | --zip) --out <path>`
Exactly one mode (mutually exclusive group, exit 2 otherwise). `--include-pending` is `--site`-only:
combined with `--book` / `--zip` it exits 2 `USAGE_ERROR` inside `cmd_export`
(bare `--include-pending` is rejected by the required mode group, also exit 2).

- `--book`: self-contained single-file HTML (chapter/book category spans and `<title>` resolve Chinese labels from
  `<store_root>/categories.json` with the built-in default map, fail-soft, always `kd_escape_html`-escaped);
  images embedded strictly as script-inert `<img src="data:image/<mime>;base64,...">` (never raw inline SVG XML;
  `IMAGE_TOO_LARGE` warning above 2 MB per image, still embedded).
- `--site`: copies the `.kd/site/` tree to `--out` (portable folder). **Default privacy boundary:** doc pages
  carrying pending captures are re-rendered without the trailing `<details class="kd-pending-captures">…</details>`
  preview block (byte-identical to the local preview page minus that block) and media referenced exclusively by
  `capture:<slug>` owners (every owner in `site_asset_refs` capture-prefixed) is not copied; doc-owned / shared
  media is copied as usual.
- `--include-pending` keeps the local preview rendering (details block + media) as-is.
- Default `--site` is fail-closed (exit 1, no output produced, staging cleaned): it refuses when the pre-export
  derived refresh reports a warning (run `knowledgedock index` and retry), and when any staged `docs/*.html` still carries
  the `<details class="kd-pending-captures">` marker (site tree divergent from the site tables after a
  rolled-back refresh → run `knowledgedock index --rebuild` and retry); both refusals point to `--include-pending` for an
  explicit as-is snapshot.
- Staged `assets/media/**` files not covered by any current `site_asset_refs` row (orphan / rolled-back mirrors)
  are omitted from the default output.
- `--zip`: SSOT backup of `docs/` + `books/` + `captures/` + `assets/` + `categories.json` (when present) +
  `manifest-sha256.txt` (no `.kd/`; export-only — no bulk import command).
- Payloads: `--book` → `path`, `images_embedded` (+ `warnings[]`); `--site` → `path`, `files_copied`;
  `--zip` → `path`, `manifest_entries`.

### 5.17 `migrate-topicdock --from <legacy_knowledge_dir> [--mark-raw <slugs>] [--books-from-extends | --book <id:title:slugs>] [--ignore-pending]`
One-shot read-only migration from a legacy TopicDock `knowledge/` directory (0 writes to source). Refuses (exit 7) if the parent store holds a surviving legacy knowledge pending journal unless `--ignore-pending`. Preserves `k_uid` and valid slugs (anomalous slugs normalized, originals in `legacy_slugs`); maps `title`/`summary`/`tags`/`valid_for`/`category` (fallback `general` with logged mapping); status `curated` by default, `raw` for slugs listed in `--mark-raw` (comma-separated, repeatable); converts ledger-indent bodies to standard Markdown and legacy `relations` into `> [!补充]` `[[target-slug]]` cross-links; runs a 100% frontmatter+body+section+example text-coverage oracle; derives deterministic non-overlapping books under `--books-from-extends` (top-level-hub rule) or explicit repeatable `--book <id:title:slugs>` (mutually exclusive); explicitly reports skipped legacy metadata (`k_revs`, `absorbed_uids`, `origin_topics`, `tombstones`). Payload: `source`, `docs_created`, `books_created`, `documents[]` `{slug, k_uid, relpath, status, category, legacy_slugs}`, `books[]` `{book_id, title, category, chapters}`, `oracle {passed, docs_checked, units_checked}`, `skipped_metadata`, `domain_mapping[]`, `slug_normalizations[]`, `legacy_slugs`, `marked_raw`, `pending_ignored`, `source_writes: 0`, `undo_entry_id`/`undo_state`.

### 5.18 `category list` / `category set <category> <label>` / `category remove <category> [--no-undo] [--ignore-interrupted]`
Manages `<store_root>/categories.json` (`{"schema_version": 1, "labels": {"<cat_slug>": "<label>"}}`, UTF-8 JSON, sorted keys, 2-space indent, trailing newline): top-level keys exactly `schema_version` (integer 1) and `labels` (dict); every key fullmatches `^[a-z0-9][a-z0-9-]{0,31}$`; every label is a non-empty string with `len(label.strip())` in `1..64` and no newline/ASCII control chars (`< 0x20` or `0x7f`). Built-in default Chinese labels cover 12 categories (`llm-engineering`, `retrieval-and-algorithms`, `system-architecture`, `product-and-tooling`, `information-retrieval`, `architecture-principles`, `concurrency`, `data-lifecycle`, `data-portability`, `interface-design`, `storage-architecture`, `general`); `categories.json` labels override them; unresolved slugs fall back to the raw slug; a missing file is a legal empty override.

- `category list` — read-only; lists effective labels. **Fail-closed**: corrupt JSON/schema → exit **7** `INVALID_INPUT`; `schema_version != 1` → exit **6** `SCHEMA_VERSION`; error text points to `knowledgedock doctor`; 0 disk writes. Payload: `action: "list"`, `categories[]` `{category, label, custom}`, `count`.
- `category set <category> <label>` — guarded mutation (`INTERRUPTED_OP`, `SHA_PLAN`, `UNDO_TOO_LARGE`; `--no-undo` / `--ignore-interrupted`); inside the exclusive `FileLock` reads the live file with the same fail-closed validation, then builds `create`/`replace` `KdFileChange` by live SHA, writes the undo ring entry, atomically replaces `categories.json`, and runs `_kd_post_commit_sync`. Payload: `action: "set"`, `category`, `label`, `relpath: "categories.json"`, `file_sha256`, `undo_entry_id`, `undo_state`, optional `derived_sync_warning`.
- `category remove <category>` — same guarded mutation; removing the last key keeps `"labels": {}`. Missing key → exit **5** `NOT_FOUND` (0 disk writes). Payload: `action: "remove"`, `category`, `relpath`, `file_sha256`, `undo_entry_id`, `undo_state`.

Examples: `knowledgedock category set retrieval-and-algorithms "信息检索与图算法" --json`; `knowledgedock category list --json`; `knowledgedock category remove retrieval-and-algorithms --ignore-interrupted --json`; `knowledgedock undo` restores the previous `categories.json` bytes. Corrupt/high-version file recovery: fix or delete `categories.json` (restore from `knowledgedock export --zip` when available), then rerun `knowledgedock index` or `knowledgedock category set`; `knowledgedock doctor` reports the problem (never silently overwritten). Read-only consumers (`knowledgedock export --book`, site refresh) are fail-soft and fall back to the built-in default map.

## 6. Warning codes (non-blocking `warnings[]` entries `{code, message, ...}`)

| Code | Emitted by | Payload extras |
| --- | --- | --- |
| `PENDING_OVERLAP` | `capture` (H1) | `entry_id`, `op`, `files[]`, `resolution_paths` (`knowledgedock undo`, `knowledgedock undo --discard-pending --yes`) |
| `EMPTY_RAW_STUB` | `capture --delete` | — |
| `MISSING_CALLOUT` | `write` | — |
| `TEXT_WALL` | `write` | `lines[]` |
| `DANGLING_LINKS` | `write` | `targets[]` |
| `LEGACY_HEADING_MARKERS` | `write` | `headings[]` |
| `IMAGE_TOO_LARGE` | `export --book` | — |
