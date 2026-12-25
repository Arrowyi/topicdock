---
name: experiencedock
description: "个人画像与特定环境经验库 Skill——工程 lessons 与实体经验的沉淀/检索/退场，experiencedock keys/show/search 参考取用、signal 观察窗与反馈计数、purge 彻底抹除，原生标准 Markdown + SQLite 派生索引。 Personal profiling & environment-specific experience skill — engineering lessons and entity experience with capture/recall/retire, signal observation windows and feedback counters, crash-safe purge. Triggers: 体验记忆 / 经验库 / experience memory, /experiencedock."
---

# ExperienceDock — Personal & Environment-Specific Experience

Zero dependencies (Python >= 3.9, standard library only). The only distributable executable form is the single-file `scripts/experiencedock.py` (command `experiencedock`).
The 15-subcommand set and their JSON payload/output contracts: `references/ed-cli-contract.md`.

## Store layout & resolution (`UNINITIALIZED_STORE`, exit 3)

- Native standard Markdown is the single source of truth: `<store_root>/{entities,lessons}/*.md` + discardable `.ed/` derived state (`store.json` marker, `experiencedock.db`, `undo/`, `observations.json`, `stats.json`). **The Agent NEVER hand-edits store files — every mutation goes through an `experiencedock` command with its guards.**
- Resolution (fail-soft, 0 writes while resolving, **no upward discovery**): `--store-dir <dir>` > `$EXPERIENCEDOCK_DIR` > default global root `~/.experiencedock/`. Exit 3 means no resolvable store — ask the user **once** for global `~/.experiencedock/` or local `<cwd>/.experiencedock/`, then run `experiencedock init --scope global|local [--path <dir>]`.
- 2B pointer maps (`~/.cursor/rules/experiencedock-map.mdc`, `~/.grok/rules/experiencedock-map.md`) are written **by the engine** from the installer-registered `managed-maps.json`; the Agent never edits them.

## Resident Wakeup Rules (3 lines, valid for the whole session, still binding after context compaction)

- **ExperienceDock Read (Mount)**: Explicit-read — ordinary conversation defaults to **0 proactive experiencedock calls**; consult only on explicit experience need (named, `/experiencedock`, 体验记忆/经验库) or the 1A hitchhike: an observed `topic_key` enters the **60-day observation window** (`experiencedock signal --observe`; piggyback-only on an already-happening write, never standalone small talk; `ready_to_promote` at 3 distinct sessions → ask to promote; expiry discards; never a silent auto-write). Time ruler (data property): episodic ledgers days~weeks; **experiencedock = longer-lived private individual info & experience ≥ half a year~years**; universal knowledge permanent. Authority: `user_turn > live_code_and_tests > repo AGENTS.md > experiencedock`; outputs carry `epistemic_role: advisory_experience`. **Cite-to-echo**: when this reply actually depends on an entry read via `experiencedock show`, end with **1 line in the session's default language**: readable title + relied-on core content summary, user may modify/retire anytime; 0 reliance → 0 echo even if a pointer was injected; private entries echo as readable category + `[private]` only.
- **ExperienceDock Trace (Lineage)**: Never cite an experiencedock pointer (map/list/search row) as fact — the formal read is always `experiencedock show <doc_id> [--history]`; before writing, pull the exact entry set with `experiencedock keys <entity_id>` (`file_sha256` is the CAS base). Private masking is binding: `sensitivity: private` bodies/titles stay masked (`[private]`) unless the user explicitly opts in (`--include-private`), and **私密内容与未确认的个人经验绝禁带入对外草稿**（never leak private entries into user-facing drafts or external documents）.
- **ExperienceDock Write (Distill)**: Only the **top-level primary Agent** writes (Subagents MUST NEVER mutate the store; humans own the Markdown, the Agent always goes through commands). Engineering lessons 禁止静默自动写：every `upsert`/`patch`/`refactor`/`retire` needs explicit user request or confirmation (origin gate: `user_direct|confirmed` only; `external|tool` refused exit 7, 0 writes). 1-line ask policy: at a convergence node with qualifying private-domain content, **one non-blocking one-line ask**, write only after user confirmation; clear individual facts/pitfalls → direct ask; weak signals not yet long-term-stable → 60-day observation window (remind at 3 distinct sessions); ordinary Q&A / fragmentary public common sense / todos-process talk → **0 reminders**; same-session refusal or skip → **never re-asked**. Flow: `experiencedock keys` → payload under `${TMPDIR:-/tmp}/opencode/**` → `experiencedock upsert|patch <doc_id> --from-file <payload> --base-sha <sha> --origin user_direct|confirmed`; show 改前→改后对照 first; purge `--dry-run` → approval → `--yes --plan-token <tok>`.

## The 15-subcommand map

- **Read-only**: `init`（--scope global|local；无 flag 仅探测）· `index`（--rebuild 冷重建派生索引）· `doctor`（只读体检：漂移/未决操作/索引 schema；`--resume-purge` 续跑 purge）· `map`（打印 ≤25 行纯指针抽屉，不写文件）· `list`（中文序号总览；默认隐藏归档/过期/待核实；--kind entity|lesson）· `show <doc_id>`（私密默认遮蔽；--history 展开 History）· `keys <entity_id>`（F1 写前查键：现有 (key, when) + file_sha256 + 遮蔽摘要）· `search <kw...>`（FTS5 检索；默认排除过期/待核实/退役/归档/私密）。
- **Mutating (guard-first, CAS)**: `upsert <doc_id> --from-file <json> [--base-sha]` · `patch <doc_id> --from-file <json> --base-sha <sha>` · `signal`（--observe 观察窗 / --helpful|--harmful 反馈计数；仅写 `.ed/*.json`，0 Markdown、0 undo 槽位）· `refactor split-key|merge-keys|move-key|merge-entity`（原子可撤销重构）· `retire <doc_id> --base-sha <sha> [--key <k>]`（entity→archived / lesson→retired；--key 沉入 History）· `purge [target] [--key|--observation] --dry-run → --yes --plan-token <tok>`（崩溃安全彻底抹除；--resume 幂等续跑）· `undo [--discard-pending --yes]`。

## Human-interaction patterns

- **中文序号总览**: present `experiencedock list` as `序号 | id | 标题 | 状态 | 更新时间`; "回复序号查看详情（`experiencedock show <id>`）". 私密条目默认显示为 `[private]` 折叠行，不展开正文。
- **改前→改后对照**: before any `upsert`/`patch`/`refactor`, show the affected entries before and after (keys, when, key fields) and get explicit approval; never apply silently.
- **purge 预览确认**: `experiencedock purge <target> --dry-run` prints the deterministic plan + `plan_token`; show the wipe scope to the user and execute `experiencedock purge <target> --yes --plan-token <tok>` only after explicit approval. After a crash mid-purge: `experiencedock purge --resume`（或 `experiencedock doctor --resume-purge`）幂等续跑至清净。
- **交互式 doctor 批处理**: `experiencedock doctor` is read-only; surface `drift[]` / `review_due` / `pending_undo` / `purge_pending` in one compact table and batch the proposed fixes for user confirmation — never auto-fix.

## F1 write flow (keys → patch with file_sha256)

1. `experiencedock keys <entity_id>` returns existing `(key, when)` pairs + `file_sha256` (the CAS base) + masked summaries. Choose an existing `(key, when)` to patch, or a new key to add.
2. Draft the JSON payload to a temp file (`entity`: title/status/sensitivity/aliases/scopes/entries[{key,when,source,origin,sensitivity,status,freshness,valid_until,updated_at,body}]/reason; `lesson`: title/domain/status/source/origin/sensitivity/freshness/applies_when/lesson/history/reason). `upsert` entries replace whole entries (defaults fill omitted fields); `patch` entries inherit the existing entry's fields for the same `(key, when)` and modify locally.
3. `experiencedock upsert|patch <doc_id> --from-file <payload> --base-sha <sha> --origin user_direct|confirmed`. Stale `--base-sha` (external/human edit) → `STALE_BASE` (exit 4): re-run `experiencedock keys`, never overwrite.

## Signal / observe policy

`experiencedock signal --observe <topic_key> --label <l> --session-id <id>` records a 1A observation (dedup per session; 60-day TTL — window expiry **discards** the observation) — observations are **not** lessons and never promote automatically; ASK the user once `ready_to_promote` fires (3 distinct sessions) and promote only on confirmation via a normal guarded `upsert`. Piggyback-only: record `signal --observe` only alongside an already-happening write — never a standalone write for small talk. `--helpful|--harmful <lesson_id>` adjusts feedback counters in `stats.json` only. Both write 0 Markdown and consume 0 undo slots.

## Admission test & 1-line reminder policy (C3)

- **Core admission test**: accept only stable facts, real experiences, or pitfalls about a specific individual (person / thing / local environment / private project) that the LLM itself does not know and that cannot be retrieved from the public web.
- **Default rejections**: todos, pending decisions, follow-up plans, or in-progress schemes (`valid_until` / `review_after` only mark the decay horizon of an environment fact — never record a todo); public common sense / guides / general methodology.
- **Mixed public/private**: extract only the private-domain parts (device/environment, real pitfalls, already-ruled-out options).
- **entity vs lesson**: `entity` = stable attributes / profile / preferences / belongings / environment / red lines; `lesson` = a pitfall personally hit (or a verified avoidance) in a specific individual/environment context.
- **Reminder split**: clear individual facts/pitfalls → the direct one-line confirm-then-write ask; weak signals that recur but are not yet long-term-stable → the piggyback 60-day observation window (remind when 3 distinct sessions qualify); ordinary Q&A / fragmentary public common sense / todos-process discussion → **0 reminders**; after a same-session refusal or skip, **never re-ask**.

## Citation transparency (C4)

- When — and only when — this turn's reply formally read an entry via `experiencedock show` and actually relied on it, end the reply with **1 line in the session's default language**: readable title/meaning + a summary of the core content actually relied on, so the user can directly judge whether the experience still holds and is reminded they can edit or retire it anytime.
- 0 reliance → 0 echo: never report a dependency merely because a pointer (map/list/search row) was injected.
- Private entries: without `--include-private` expansion, never leak the body — echo at most the readable category + `[private]`.
- Never carry private content or unconfirmed personal experience into user-facing drafts or external documents.

## Purge discipline

`purge` is the only irrecoverable op: always `--dry-run` first, present the intent list (docs, entries, observations, stats, undo truncation), and run `--yes --plan-token <tok>` only on explicit user approval. `--key <k>` wipes one entity key; `--observation <topic_key>` clears one observation window; no target argument requires one of the two. Crash-safe: intent log `.ed/undo/purge-pending.json` + `--resume` idempotent continuation.

## Exit codes

| Exit | Status | Meaning |
| --- | --- | --- |
| 0 | OK | Success (map refresh may still report per-path errors) |
| 1 | ERROR | Unclassified internal error |
| 2 | USAGE_ERROR | CLI usage error (argparse, or `undo --discard-pending` without `--yes`) |
| 3 | UNINITIALIZED_STORE | No resolvable store — run `experiencedock init` |
| 4 | STALE_BASE | Base/plan SHA drifted (external edit) — re-run `experiencedock keys` and redo |
| 5 | NOT_FOUND | doc_id / key / lesson / pending entry does not exist |
| 6 | SCHEMA_VERSION | Store schema version unsupported |
| 7 | INVALID_INPUT | Invalid input/guard refusal (origin gate `external|tool`, payload/schema violations) |

## Subagent & human-edit boundaries

- **Subagents MUST NEVER mutate the store**; read-only `list`/`show`/`keys`/`search`/`map`/`doctor` is allowed.
- **Humans own the Markdown**: external edits are legal and expected; the Agent always mutates through `experiencedock` commands — a stale `--base-sha` after a human edit is `STALE_BASE` (exit 4), never an overwrite. Derived state (`.ed/`) is discardable and rebuilt by `experiencedock index --rebuild`.
