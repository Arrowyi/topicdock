---
description: "ExperienceDock experience memory entry — with no arguments, show the 中文序号 overview and guide read/write/purge; with an argument, list, show, search, write, or manage experience docs. Keywords: 体验记忆 / 经验库 / experience memory, 列表 / list, 看 <id> / show <id>, 搜 <关键词> / search <kw>, 记 / write, 课 / lesson, purge, undo."
---
<!-- experiencedock:command-managed -->

# /experiencedock: ExperienceDock Experience Memory

The user invoked the `/experiencedock` command; the text appended after the command is: $ARGUMENTS

Every Agent mutation goes through an `experiencedock` command with its guards — never hand-edit store files. Full contract: the `experiencedock` skill's `references/ed-cli-contract.md`.

## 1. Check the arguments first

- **No appended arguments** — 中文序号总览: call `experiencedock list` and present rows as `序号 | id | 标题 | 状态 | 更新时间` (private entries shown as folded `[private]` rows; archived/retired hidden by default). Below the list, in natural language: "回复序号查看详情，或直接给出关键词检索、说明要沉淀的经验。" If `experiencedock list` reports exit 3 (`UNINITIALIZED_STORE`), ask once whether to build the global `~/.experiencedock/` or a local `<cwd>/.experiencedock/` store, then run `experiencedock init --scope global|local` and re-list.
- **`搜 <关键词...>`** — call `experiencedock search <kw...>`; results are `epistemic_role: advisory_experience` pointers — never ground truth; confirm load-bearing claims against live code/tests (`user_turn > live_code_and_tests > repo AGENTS.md > experiencedock`) before relying.
- **`看 <id>`** — call `experiencedock show <id>` (add `--history` to expand History); present the body exactly as stored, honoring private masking (`[private]` stays masked unless the user explicitly opts in with `--include-private`). When the reply actually depends on the shown entry, end with **1 line in the session's default language**: readable title/meaning + a summary of the core content actually relied on, reminding the user they can modify or retire the entry anytime (0 reliance → 0 output — never claim a dependency from an injected pointer alone; private entries echo as readable category + `[private]` only).
- **`键 <entity_id>` / `keys`** — call `experiencedock keys <entity_id>` before any write: existing `(key, when)` pairs + `file_sha256` (the CAS base).
- **`记 <entity_id>` / `记 lesson`** — guarded write: reminders follow the 1-line ask policy — clear individual facts/pitfalls get **one non-blocking one-line ask** (write only after user confirmation); weak signals not yet long-term-stable ride the 60-day observation window instead (remind when 3 distinct sessions qualify); ordinary Q&A, fragmentary public common sense, and todos/process talk get **0 reminders**; a same-session refusal or skip is **never re-asked**. Build the JSON payload file under `${TMPDIR:-/tmp}/opencode/**`, show the 改前→改后对照, and run `experiencedock upsert|patch <doc_id> --from-file <payload> --base-sha <sha> --origin user_direct|confirmed` only after explicit user confirmation. Engineering lessons are never written silently or automatically; `origin external|tool` is refused (exit 7, 0 writes).
- **`信号 <topic_key>`** — 1A observation window: `experiencedock signal --observe <topic_key> --label <l> --session-id <id>` (60-day TTL; expiry discards; never auto-promotes — ask the user once `ready_to_promote` fires at 3 distinct sessions, then promote via a guarded `upsert`; piggyback-only alongside an already-happening write, never a standalone write for small talk). `赞 <lesson_id>` / `踩 <lesson_id>` → `experiencedock signal --helpful|--harmful <lesson_id>`.
- **`重构 <split-key|merge-keys|move-key|merge-entity> ...`** — atomic reversible refactor: plan first, show impact, apply with `--base-sha` after approval.
- **`退场 <doc_id>`** — retire: `experiencedock retire <doc_id> --base-sha <sha>` (entity→archived / lesson→retired; `--key <k> [--when <w>]` retires a single entry into History).
- **`抹除 <target>`** — purge (irrecoverable): always `experiencedock purge <target> --dry-run` first, show the deterministic plan + scope, then `experiencedock purge <target> --yes --plan-token <tok>` only after the user explicitly approves. Mid-crash recovery: `experiencedock purge --resume`.
- **`撤销`** — undo: plain `experiencedock undo` (applies the newest committed entry); to abandon a stuck `pending` marker, `experiencedock undo --discard-pending` shows the preview and exits 2 — run `experiencedock undo --discard-pending --yes` only after explicit user consent.
- **`诊断`** — `experiencedock doctor` (read-only): present `drift[]` / `review_due` / `pending_undo` / `purge_pending` as one compact table and batch proposed fixes for confirmation; never auto-fix.
- **`索引 [--rebuild]`** — derived index sync: `experiencedock index [--rebuild]`.
- **`地图`** — print the pointer drawer without writing files: `experiencedock map`.

## 2. After every mutating command

Echo the engine's returned state in one line (`doc_id` / `file_sha256` after `upsert|patch`, `plan_token` after `purge --dry-run`, `undo_state` after `undo`) and surface any `warnings[]` or map-refresh errors verbatim before continuing.
