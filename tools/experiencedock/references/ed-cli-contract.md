# `experiencedock` CLI Contract (schema_version: 1)

Ground truth = the engine (`tools/experiencedock/layers/`; run `scripts/experiencedock.py <cmd> --help` for the live flag list). Every `--json` output is a single JSON object carrying `"schema_version": 1`; keys are sorted and Unicode is emitted raw (`ensure_ascii=False`). Human (non-`--json`) output is the same payload in a compact layout. `argparse` usage errors exit **2** natively. All mutating commands emit one `--json` payload per invocation.

**Store layout:** `<store_root>/` holds the Markdown SSOT (`entities/*.md`, `lessons/*.md`) and discardable derived state in `.ed/` (`store.json` marker, `experiencedock.db`, `undo/`, `observations.json`, `stats.json`, `maps.lock`). Every read payload carries the authority banner: `epistemic_role: "advisory_experience"`, `authority_order: "user_turn > live_code_and_tests > repo_AGENTS_md > experiencedock"`, and the 对外草稿禁带入 `draft_warning` — experiencedock outputs are advisory experience, never ground truth; live code and tests always win.

**Syntax constraints (engine-enforced, violations → exit 7):** `key` matches `^[a-z0-9][a-z0-9._-]{0,63}$`; `when` matches `^[a-z0-9\u4e00-\u9fff][a-z0-9\u4e00-\u9fff._-]{0,31}$`; `lesson.domain` ∈ `engineering|life|collab`; `source` (lesson and entry) ∈ `stated|inferred`; `origin` (write ops) ∈ `user_direct|confirmed` — `external|tool` is refused exit 7 with 0 disk writes; `lesson.history` must be a string; dates are `YYYY-MM-DD`.

## 1. Flags

**Global flag (accepted at BOTH positions — top level and on every subcommand):**

| Flag | Effect |
| --- | --- |
| `--store-dir <dir>` | Explicit store root (overrides `$EXPERIENCEDOCK_DIR` and `~/.experiencedock/`) |
| `--no-map-sync` | Suppress the bound 2B map refresh (zero writes to any registered map file) |

**Per-subcommand flag:** every subcommand accepts `--json` (JSON output mode); the top-level parser does **not** accept `--json` — always write `experiencedock <subcommand> --json ...`, never `experiencedock --json <subcommand>` (the latter is an argparse usage error, exit 2).

## 2. Store resolution precedence (fail-soft, 0 writes while resolving, no upward discovery)

1. `--store-dir <dir>` (explicit, either position);
2. `$EXPERIENCEDOCK_DIR` (store root);
3. Default global store `~/.experiencedock/` (marker `.ed/store.json` must exist).

Miss everywhere → `UNINITIALIZED_STORE` (exit 3). `init` is the only command that creates a store.

## 3. Exit codes

| Exit | Status | Raised by |
| --- | --- | --- |
| 0 | `OK` | Success (`map_refreshed: false` + per-path refresh errors still exit 0) |
| 1 | `ERROR` | Unclassified engine error |
| 2 | `USAGE_ERROR` | Bad CLI usage; `undo --discard-pending` without `--yes` |
| 3 | `UNINITIALIZED_STORE` | No resolvable store |
| 4 | `STALE_BASE` | Live SHA/plan-token drift (external edit) — re-run `experiencedock keys` and redo |
| 5 | `NOT_FOUND` | Missing doc/key/entry/lesson/purge target/pending entry |
| 6 | `SCHEMA_VERSION` | Store schema version unsupported |
| 7 | `INVALID_INPUT` | Invalid input or guard refusal: origin gate (`external|tool`), `INTERRUPTED_OP`, key/when/domain/source/sensitivity/frontmatter/payload violations |

Guard refusals leave 0 disk writes (guard-first ordering inside the store lock, before any `pending` undo entry is written).

## 4. Undo ring & pending semantics

- Location `<store>/.ed/undo/`: committed entries `<8位seq>.json`; pending intent `<8位seq>-pending.json` (written before the target write, promoted to committed after write + index sync). Entry schema v1: `{schema_version, entry_id, state: "pending"|"committed", op, created_at, files: {relpath: {pre_sha, intended_post_sha, pre_bytes(base64)}}, created_paths}`.
- Ring caps: ≤ **5 committed** entries and ≤ **5 MB** committed bytes total; the oldest committed entry is evicted beyond either cap; `pending` entries are pinned. Any leftover `*-pending.json` (or `purge-pending.json`) trips the next write's `INTERRUPTED_OP` gate (exit 7).
- `experiencedock undo` (no flags): applies the newest committed entry; EVERY file's live hash is verified before ANY file is written — each file is restored only when the live hash equals `pre_sha` or `intended_post_sha` (or the file is absent for never-created/deleted paths); otherwise `STALE_BASE` (exit 4, 0 writes, entry kept). Payload: `resolved[]` (each `{entry_id, op, from_state, files[]}`), `files[]`, `undo_entry_id`, `undo_state`.
- `experiencedock undo --discard-pending [--yes]`: without `--yes` prints the affected files' live state (`relpath`, live SHA, `pre_sha`, `intended_post_sha`, match verdict) and exits **2** with 0 disk changes; with `--yes` the pending marker is dropped **without touching any workspace file** (non-destructive abandon; the committed history beneath stays intact). No pending entry → `NOT_FOUND` (exit 5).

## 5. Subcommands (15)

Common success-payload keys: `schema_version`, `status: "OK"`, `store_root`. Mutating commands additionally return `undo_entry_id` / `undo_slots_created` / `undo_state` and `map_refreshed` (bound 2B map refresh outcome; `--no-map-sync` forces `false`).

### 5.1 `init [--scope {global,local}] [--path <dir>]`
No flags → probe only (reports the resolved store; none → exit 3). `--scope global` initializes `~/.experiencedock/`; `--scope local` initializes `<cwd 或 --path>/.experiencedock/` (`--path` requires `--scope local`; `--scope global` rejects `--path`). Payload: `store_root`, `source`, `created`, `already_initialized`, `probed`.

### 5.2 `index [--rebuild]`
Sync derived SQLite/FTS5 state from the Markdown SSOT. `--rebuild` drops and cold-rebuilds all derived tables. Read-only over the Markdown; fail-soft.

### 5.3 `doctor [--hook-debug] [--resume-purge]`
Read-only health check: `drift[]` / `drift_count`, `index_present` / `index_status` / `index_schema_version`, `interrupted_ops` (`pending_undo[]`, `purge_pending`), `review_due[]` / `review_due_count`, `store_schema_version`, `clean`. `--hook-debug` shows `${XDG_STATE_HOME:-~/.local/share}/experiencedock/hook-debug.jsonl`. `--resume-purge` is the only write path: idempotently resumes an interrupted purge from `.ed/undo/purge-pending.json` to completion.

### 5.4 `map`
Prints the ≤25-line pure pointer drawer (same entries and renderer as the 2B syncer) to **stdout only** — never writes a file. `.mdc`-shaped frontmatter is not applied; payload: `map_text`, `line_count`.

### 5.5 `list [--kind {entity,lesson}] [--include-private] [--include-archived]`
中文序号总览 rows. Default hides archived entities and excludes `needs_review`/`retired` and expired (`valid_until < today`) items; `sensitivity: private` entries appear masked. Payload: `entities[]`, `lessons[]`, `kind_filter`, `banner`.

### 5.6 `show <doc_id> [--history] [--include-private] [--include-archived]`
Full doc view. Private masking is binding by default: private bodies/summaries render as `[private]`; entity-level private also masks title/aliases (`title_masked: true`) and such docs never appear in triggers/2B maps. `--history` expands the History section under the same masking rules. Payload carries the full frontmatter scalars + `review_due` + `valid_until`.

### 5.7 `keys <entity_id> [--include-private] [--include-archived]`
F1 pre-write lookup: existing `(key, when)` pairs with per-entry fields, the doc's `file_sha256` (the CAS base for `--base-sha`), and masked summaries.

### 5.8 `search <query...> [--include-private] [--include-archived]`
FTS5 retrieval (CJK-friendly). Default excludes expired/`needs_review`/retired/archived/private. Payload: `hits[]`, `keywords[]`, `recall {hit_count, token_count}`, `epistemic_role: "advisory_experience"`, `draft_warning`.

### 5.9 `upsert <doc_id> [--kind {entity,lesson}] --from-file <json> [--base-sha <sha>] [--origin <o>]`
Creates a new doc (`--kind` required, no `--base-sha`) or adds/replaces entries in an existing doc (`--base-sha` from `keys` required). Payload file must be a UTF-8 JSON object (missing/unreadable/non-JSON → structured error). Entity fields: `id/kind/title/status/sensitivity/aliases/scopes/legacy_ids/updated_at/entries[{key,when,source,origin,sensitivity,status,freshness,valid_until,updated_at,body}]/reason`; lesson fields: `title/domain/status/source/origin/sensitivity/freshness/aliases/scopes/entities/verify_target/from_topicdock/see_knowledgedock/valid_until/updated_at/applies_when/lesson/history/reason`. `upsert` entries replace whole entries (defaults fill omitted fields). Success payload: `created`, `doc_id`, `kind`, `file_sha256`, `files[{relpath,kind,file_sha256}]`, `touched_entries[]`, `origin`, `map_refreshed`, `undo_*`.

### 5.10 `patch <doc_id> [--kind {entity,lesson}] --from-file <json> --base-sha <sha> [--origin <o>]`
Local modification of an existing doc/entry: patch entries inherit the existing entry's fields for the same `(key, when)` and apply only the provided fields. Same payload schema and guard flow as `upsert`; a drifted `--base-sha` is `STALE_BASE` (exit 4).

### 5.11 `signal (--observe <topic_key> --label <l> --session-id <id> | --helpful <lesson_id> | --harmful <lesson_id>) [--entity-id <id>] [--key <k>]`
F3 sidecar-only signal: `--observe` upserts a 1A observation window entry in `.ed/observations.json` (60-day TTL; `expires_at` computed at write; per-session dedup via `--session-id`; requires `--label`), `--helpful/--harmful` adjust counters in `.ed/stats.json`. **0 Markdown writes, 0 undo slots** (`markdown_sha256_unchanged: true`, `undo_slots_created: 0`). Observation payload: `observation {topic_key, label, first_seen, last_seen, expires_at, sessions[]}`, `session_count`, `expired_removed`, `ready_to_promote`; feedback payload: `lesson_id`, `stats_entry {helpful, harmful, last_feedback_at}`. Observations never auto-promote to lessons. Once `ready_to_promote` fires (3 distinct sessions) ask the user once and promote only on confirmation via a normal guarded `upsert`; window expiry **discards** the observation; record `--observe` piggyback-only alongside an already-happening write, never as a standalone write for small talk.

### 5.12 `refactor <split-key|merge-keys|move-key|merge-entity> ...`
Four atomic, fully-undoable restructurings: `split-key` (one entry → multiple `when` variants; original sinks into History), `merge-keys` (key_b into key_a; conflicts sink into History), `move-key` (all `when` variants of a key move into another entity; both docs CAS), `merge-entity` (source entity merged into target: list unions, entry migration, source doc deleted). Each subcommand has its own `--help`; all run the guard-first CAS flow.

### 5.13 `retire <doc_id> [--key <k>] [--when <w>] --base-sha <sha> [--origin <o>]`
Exit path: entity → `archived`, lesson → `retired`. `--key` (entity only) retires a single entry (sinks into History); `--when` disambiguates multiple `when` variants of the same key. Requires the CAS base from `keys`.

### 5.14 `purge [<target>] [--key <k>] [--observation <topic_key>] (--dry-run | --yes --plan-token <tok>) [--resume]`
Crash-safe, idempotent, irrecoverable wipe. `<target>` = `doc_id` or `entity:<id>` / `lesson:<id>`; key-level wipe via `--key` (entity only) or observation-window cleanup via `--observation`. `--dry-run` prints the deterministic plan + content-bound `plan_token` (0 writes). Bound step order: dry-run precompute → locked `plan_token` validation + `pending`-undo refusal → (a) intent log `.ed/undo/purge-pending.json` before any deletion → (b) truncate the undo ring at the newest entry touching any affected path — that entire entry and ALL older entries are deleted (full files, all records, so cross-document pre-images cannot survive), newer unrelated entries stay intact (no half-entries) → (c) delete/rewrite target Markdown + History → (d) SQLite `secure_delete` + row deletion + FTS rebuild + `wal_checkpoint(TRUNCATE)` → (e) clean `.ed/{observations,stats}.json` per the intent list → (f) 2B map refresh → (g) remove the intent log. `--resume` (and `doctor --resume-purge`) idempotently continue (b)–(g) to completion after a crash.

### 5.15 `undo [--discard-pending] [--yes]`
See §4. Plain `experiencedock undo` applies the newest committed entry; `--discard-pending --yes` abandons the pending marker non-destructively.

### 5.16 `--version`
Prints the engine version and exits 0 (top-level flag, not a subcommand).

## 6. 2B bound maps (installer-registered; engine-written)

Registry `${XDG_STATE_HOME:-~/.local/share}/experiencedock/managed-maps.json` is written by the installer (`{"schema_version": 1, "maps": [{client, path, store_root, sentinel}]}`) and only **read** by the engine. On every mutating command the engine refreshes each registered map file whose `store_root` exactly equals the current store root and whose parent directory exists (never project `AGENTS.md`/`CLAUDE.md`; ≤25 lines; structurally excludes private entities/entries, archived, `needs_review`, `review_due` lessons and anything with `valid_until`). Map files: `~/.cursor/rules/experiencedock-map.mdc` / `~/.grok/rules/experiencedock-map.md` (sandboxed under `--dest` redirections), sentinel `<!-- experiencedock:map-managed -->`, payload rows report `map_refreshed` and per-path errors. `--no-map-sync` suppresses all of it.
