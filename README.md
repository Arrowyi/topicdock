# TopicDock

*Your topics live in one dock — plug in Claude Code, Cursor, Codex, or OpenCode anytime to continue.*

[简体中文](README.zh-CN.md)

**TopicDock is a zero-dependency personal topic memory. It saves your discussions, decisions, and progress as Markdown ledgers organized by topic, so you can pick up where you left off in any AI agent client.**

## Why TopicDock

Say you are halfway through a design in Claude Code and switch to Cursor. You have to explain everything again. Or you settle a decision in Codex, and OpenCode has never heard of it. Your progress is locked inside each client's own "session" (one conversation window), and a session ends when you change windows or clients.

TopicDock changes the unit of memory from the client-bound **session** to a **topic** that you own. A topic is stored as plain Markdown files (`topics/<topic-id>.md` plus `hops/hop-NNN.md`) and is read and written by your agent through the `topicdock` command, so it belongs to no client. Claude Code, Cursor, Codex, or OpenCode can mount the same topic at any time. The agent then sees the full set of conclusions, rejected options, open questions, and the current breakpoint, and keeps going.

The engine uses only the Python ≥ 3.9 standard library, with no third-party dependencies. Its only executable is the single file `scripts/topicdock.py`.

## KnowledgeDock

The same repository also ships **KnowledgeDock** (18 top-level subcommands, command `knowledgedock`), a sibling product: a human-first evergreen knowledge base. Every doc is ordinary Markdown (`docs/<slug>.md`) and is the single source of truth — only the guarded `knowledgedock` commands (`write` / `capture` / `book` / `merge` / `delete`) may write it, with the local index derived and rebuildable. If you used the legacy knowledge dimension of an old TopicDock store (`~/.topicdock/knowledge/`), `knowledgedock migrate-topicdock` migrates it into a knowledgedock store without touching the source. All products install with the same one-line installer — `--tool all` is the default (`--tool topicdock` installs topicdock alone) — and the full `knowledgedock` command contract lives in [`tools/knowledgedock/references/kd-cli-contract.md`](tools/knowledgedock/references/kd-cli-contract.md).

## ExperienceDock

The third sibling product, **ExperienceDock** (15 top-level subcommands, command `experiencedock`), is a personal experience memory: entity/lesson Markdown records of your preferences, environment specifics, and reusable lessons — knowledge that is personal or machine-specific rather than universal. Run `experiencedock --help` for the command overview, and see [`tools/experiencedock/references/ed-cli-contract.md`](tools/experiencedock/references/ed-cli-contract.md) for the full contract.

## Highlights & Core Concepts

- **Orthogonal dual-track ledger (`[C/R/Q]` + `[A]`).** The *knowledge & conclusions* track holds confirmed conclusions `[C]`, rejected or overturned options `[R]`, and open questions `[Q]`. The *session actions* track holds stage-level actions `[A]`, each marked `[ ]` to do, `[~]` in progress (a breakpoint), or `[x]` done. There is no lifecycle state machine. As long as a topic is not deleted, it stays active, resumable, and open to revision.
- **Two-layer Markdown ledger + derived local index.**
  - `topics/<topic-id>.md` is the current-state, single-page panorama. Each line ends with an automatic evolution tag, such as `(H001→H003)`.
  - `hops/hop-NNN.md` stores each hop (one saved increment) with its rich evidence blocks and header snapshot.
  - `topicdock.db` is a derived local SQLite index for fast lookup and undo. If it is lost, it can be rebuilt 100% from the Markdown files.
- **Upward store resolution.** From the current working directory, `topicdock` walks up parent directories looking for the pointer file `.agents/topicdock.json` (a small JSON file that points to a store directory) or a `.topicdock/` directory, checking the pointer file first at each level, and uses the nearest match. If none is found, it falls back to the global store: the path set in `~/.agents/topicdock/config.json` if that file exists, otherwise `~/.topicdock/`. If that does not exist either, it returns `UNINITIALIZED_STORE` (exit code 3) to guide you through creating a store.
- **Anchor credential line (`⚓`).** After every `topicdock save` (or `topicdock merge`), the agent echoes `⚓ TopicDock: <topic-id> (<head_hop>@<first-6-chars-of-base_sha>)` at the end of its reply. While the context is intact, the session needs no repeated database reads. If a long session is compacted (older conversation is trimmed away), the agent re-runs `topicdock use <id>` using this line and recovers the full context.
- **Optimistic concurrency control (`STALE_BASE`).** Concurrent agent windows never silently overwrite each other. When a save's `(base_hop, base_sha)` is out of date, `topicdock save` returns `STALE_BASE` (exit code 4): if your changes do not overlap (`auto_absorbable: true`), resending on `current_head` and `current_sha` absorbs them automatically; on a conflict (`auto_absorbable: false`), you choose between forking a new topic (`--fork-as <new_id>`) and replaying on top of the current head (`--force-merge`).
- **Automatic self-healing & 3-step rollback (`topicdock doctor` / `topicdock undo`).** Every command (except `topicdock init`) checks ledger integrity on startup and repairs replayable corruptions from `topicdock.db` and `hops/` (or forces a 100% cold rebuild with `topicdock doctor --rebuild`), while unrepairable corruptions or altered `topic_id` files are removed so healthy topics are never blocked. `topicdock undo` rolls back the most recent entry of a 3-deep undo stack (`save`, `amend`, `merge`, `delete`) when no newer live hop depends on it, and item/hop numbers never reuse retracted IDs.

**`topicdock match` requires SQLite with FTS5.** The FTS5 full-text module must be compiled into the SQLite that your Python interpreter links against. CPython official builds and mainstream macOS/Linux distribution builds include it by default (verified on CPython 3.9.6 / SQLite 3.43.2 and 3.13 / SQLite 3.53.4). Without FTS5, `topicdock match` reports `ERROR` (exit code 1) and `topicdock doctor` reports `match_index: unavailable`, while all other commands keep working. If you roll back to an older TopicDock engine, run `topicdock doctor --rebuild` first — the old `topicdock match` would otherwise silently return empty results for body keywords, while title-substring queries still hit.

## Three-Pillar Workflow (Read / Trace / Write)

The agent follows three habits, which the installer wires in as short resident rules. The complete workflow contract is [`SKILL.md`](tools/topicdock/SKILL.md).

- **Read (mount a topic).** The agent mounts a topic via `topicdock use`, `topicdock match`, or `/topicdock` when it opens a session's first topic, when you name a topic, or when you switch topics. Later turns in the same session and role talk directly, with zero repeated lookups. After context compaction, the agent recovers the topic from the `⚓` line of its previous message.
- **Trace (go to the evidence).** Before answering questions about an existing `[C]`, `[R]`, `[Q]`, or `[A]` item, the agent runs `topicdock trace <topic_id> <item_id>` to pull the full historical evidence from `hops/hop-NNN.md` instead of guessing from a one-line summary.
- **Write (save at natural convergence points).** Only the top-level primary agent runs `topicdock save`. It saves at the 4 natural convergence points (a conclusion reached or overturned, an open question raised, an action finished or paused at a breakpoint, a topic switch or wrap-up), in the same turn before replying. It uses `--amend` within the same session and `actor`, and creates a new hop across sessions or `actor` switches. The reply then echoes the `⚓` line. Never edit the Markdown files by hand.

```bash
topicdock match --topic jwt --topic refresh-token      # find candidate topics by keyword
topicdock use auth-refactor                            # mount: full ledger + head_hop + full base_sha
topicdock trace auth-refactor C2                       # trace: every evidence block and the fate of C2
topicdock save --stdin --json --amend < payload.json   # same-session increment: update the current hop in place
```

**Global flags** can go before or after the subcommand:

- `--json`: indented JSON output.
- `--store-dir <dir>`: use this store directory explicitly.
- `--workspace <dir>`: override the starting point of store resolution (default: the current directory).

See [`SKILL.md`](tools/topicdock/SKILL.md) for the complete agent workflow contract, and [`references/cli-contract.md`](tools/topicdock/references/cli-contract.md) for all 13 top-level subcommands, JSON payload/output schemas, and exit codes `0–7`.

## The /topicdock Command

After installation, type `/topicdock` in your client to mount or switch topics. It is one command, not a command family. `/topicdock` is installed as a command file for `claude` (`~/.claude/commands/topicdock.md`) and `opencode` (`~/.config/opencode/commands/topicdock.md`). On `cursor` (2.4+), `codex`, and `grok`, the skill itself carries the entry (Grok CLI exposes skills as `/name` slash commands).

- **Direct mount with an argument.** `/topicdock <id|index>` calls `topicdock use <id|index> --trace auto` to mount that topic, which also loads the full history of every open `[Q]` item and `[~]` breakpoint. The agent receives the ledger text and continues with the three-pillar workflow.
- **Guided flow without an argument.** `/topicdock` calls `topicdock use` with no argument, and what you see depends on how many topics the store holds:
  - **0 topics:** the agent asks what you want to work on, then creates the topic.
  - **Exactly 1 topic:** it mounts directly.
  - **2 or more topics:** it shows page 1 as a list, with rows in the format `序号 | 标题 | id | 更新时间` (index | title | id | updated at). Below the list are plain-language prompts that adapt to the list's actual state:
    - Reply with an index to mount that topic.
    - Reply `删 <序号>` ("delete `<index>`") to delete. The agent first shows a dry-run preview, and nothing is deleted until you reply with that topic's exact `topic_id`.
    - Reply "next page" or "all" if there are more pages.
    - Give a keyword to filter the list.

  The list exists only for choosing and deleting.
- **Argument passing.** Any text after the command is passed to the agent. If it looks like `<id|index>`, the agent runs `topicdock use <id|index> --trace auto` directly. Otherwise it falls back to the no-argument guided flow above.

Reinstalling upgrades TopicDock-managed command files, and uninstalling removes them. A custom file of yours with the same name is left untouched: the installer warns and skips it, so it is never silently overwritten.

## Cross-Window Sync Hooks & Turn-End Save Guard

When TopicDock is installed for a host with hook support, a standalone probe script (`topicdock_hook.py`) runs at hook events and performs two duties (full contract: [`references/cli-contract.md`](tools/topicdock/references/cli-contract.md) §9–§10):

- **Cross-window sync pointer.** On every prompt submit (OpenCode V2 via a thin plugin, TRAE via `hooks.json`), it keeps a mounted topic's premises fresh across windows — with zero user-agent turns:
  - **Steady state costs nothing.** When no other window changed your mounted entities, the probe returns 0 bytes and injects nothing — 0 injected tokens, 0 extra tool steps, no prompt-cache invalidation. The OpenCode plugin bridge is bounded at 500ms.
  - **On a change, one ID-only pointer.** A single `[TopicDock sync] …` line (≤600 characters) is injected. It carries only validated IDs (topic/hop/item ids) — never stored prose, never CAS credentials — plus the authoritative command to rerun, e.g. `auth-refactor advanced H001->H005 -> topicdock use auth-refactor --trace auto`. The agent runs that remount in the same turn and continues on fresh premises.
- **Turn-end forgotten-save guard** (the four wired hosts: OpenCode V2, TRAE/TRAE-CN, Claude Code, and Cursor — Grok Build Desktop rides the cursor adapter). At turn end, a mounted topic with substantive unsaved work gets **one bounded rescue follow-up** — max 1 per user turn, and the rescue text always permits a 1-line no-op if no convergence node was reached. A real `topicdock save` resets the backoff; after repeated declines the guard backs off adaptively (6 → 12 substantive turns between rescues, then quiet with 1 bounded wrap-up escape hatch). An **unmounted** session crossing a substantive-work threshold gets 1 passive nudge (0 extra turns) plus a separate 1-time extreme single-turn rescue. The rescue deliberately extends one turn on the wired hosts — that is its purpose; it is never a trap and never a loop.
- **Both opt-outs.** Install time: `--no-stop-guard` / `--with-stop-guard` (sticky across a bare `--upgrade-only`; `--with-stop-guard` re-wires opted-out clients). Runtime: the kill switch `TOPICDOCK_STOP_GUARD=0` (also `false` / `off` / `no`, case-insensitive).
- **Fail-open everywhere.** The sync pointer and every failure path of every hook (a deleted script, a missing interpreter, lock contention, a busy store, a corrupt database) exit 0 and inject nothing; the steady state never blocks a prompt. Hook state is advisory: `topicdock doctor` reports installed-hook health in its top-level `sync_hook` check (missing-script / stale-config diagnostics) without changing the exit code.
- **Cursor has no pre-prompt sync-pointer injection** (Layer-1 fallback): on Cursor, cross-window freshness relies on the workflow discipline in [`SKILL.md`](tools/topicdock/SKILL.md) alone — but Cursor IS a stop-guard host (turn stamps, post-tool observation, stop rescue), as is Grok Build Desktop via the cursor adapter.
- **TRAE note:** hooks may require a local/permitted run mode to read the store and write watermarks; fresh or subagent sessions with no recorded watermark inject nothing. `topicdock doctor`'s `sync_hook` check surfaces missing-script or stale diagnostics — the mitigation is diagnostic visibility, not silent failure.

## Installation

**Requirements:** Python ≥ 3.9 and nothing else. It uses only the standard library, so there is no `pip install`.

**One-line install.** Run it in a terminal, or paste it into an AI agent chat:

```bash
curl -fsSL https://raw.githubusercontent.com/Arrowyi/topicdock/main/scripts/install.sh | bash
```

- To read the script before running it, pipe it to a pager instead: `curl -fsSL https://raw.githubusercontent.com/Arrowyi/topicdock/main/scripts/install.sh | less`. It is plain text, not compressed or obfuscated.
- In an AI agent chat (Claude Code, Cursor, OpenCode, Codex, TRAE), paste the command as-is. The agent runs it and completes the install.
- **One line, any client set.** Add `--client auto` to install every host detected on your machine, a comma list for an exact set (`--client opencode,cursor,trae`), or a single name (`--client cursor`, `--client grok`, `--client trae`, `--client trae-cn` for the TRAE China build). With no arguments, the script upgrades the clients already installed on your machine (preserving their existing hook state). If none has ever been installed, it prints example commands for all clients and exits with code 2. Re-run it with `--client`. `--with-hooks` / `--no-hooks` gate hook wiring explicitly; a bare upgrade never silently adds hooks to a hook-less install. `--no-stop-guard` / `--with-stop-guard` opt out of / re-enable the turn-end save guard (sticky across a bare upgrade).
- The install injects a resident wake-up rule block into `<cwd>/AGENTS.md` in your **current working directory** for `opencode` / `codex` (`<cwd>/CLAUDE.md` for `claude`; `<cwd>/.trae/rules/topicdock.md` for `trae` / `trae-cn`, shared by both TRAE builds). `cursor` and `grok` instead get user-global rule files (`~/.cursor/rules/topicdock.mdc`, `~/.grok/rules/topicdock.md`, with dedup; see the notes below) that load in every workspace. Run the installer from your project root so the rules land in your project's root files. The block includes the engine call path for your machine, and injection is idempotent, so re-running it is safe. On uninstall, the block is kept or removed depending on whether other installed clients still need it.

**Install from source.** Clone the repository and run:

```bash
python3 scripts/install.py --client claude|opencode|cursor|codex|trae|trae-cn|grok|auto|all [--dest <dir>] [--with-hooks|--no-hooks] [--no-stop-guard|--with-stop-guard] [--uninstall]
```

`install.py` does the following:

`scripts/topicdock.py` and `scripts/topicdock_hook.py` are build-generated artifacts (`scripts/build.py`, gitignored); installing from a fresh source clone rebuilds them automatically.

1. Copies `tools/topicdock/SKILL.md`, `tools/topicdock/references/`, and the engine (`scripts/topicdock.py` + the sync-hook probe `scripts/topicdock_hook.py`) into the client's skill directory.
2. Idempotently injects the resident wake-up rule block into `<cwd>/CLAUDE.md` (`claude`) or `<cwd>/AGENTS.md` (`opencode` / `codex`; `<cwd>/.trae/rules/topicdock.md` for `trae` / `trae-cn`, shared by both TRAE builds), or writes a user-global rule file: `~/.cursor/rules/topicdock.mdc` (`cursor`, `alwaysApply: true`) / `~/.grok/rules/topicdock.md` (`grok`, deduplicated against the cursor rule).
3. Installs the `/topicdock` command file for `claude` and `opencode` (see the table below). `--dest <dir>` installs somewhere other than the default client locations, redirects command files to `<dest>/<client>/commands/`, shared rules to `<dest>/rules/` and global rules to `<dest>/<client>/rules/`, and skips creating the global store.
4. For hook-capable clients, wires the sync hooks (OpenCode plugin directory with the recorded interpreter/script paths; TRAE `~/.trae[-cn]/hooks.json` `SessionStart` + `UserPromptSubmit` entries, idempotent JSON merge) — unless `--no-hooks`; every POSIX hook command is a `{ ... || true ; }` brace group (PowerShell keeps `& ... ; exit 0`), so a deleted script or missing interpreter can never block a prompt. For the four stop-guard hosts it also wires the turn-end save guard (Claude Code `~/.claude/settings.json` + Cursor `~/.cursor/hooks.json` stop events; TRAE `PostToolUse` + `Stop` entries; the OpenCode plugin's turn-end hook), `--no-stop-guard` skips it and persistently opts that client out.
5. Creates a symlink at `~/.local/bin/topicdock` pointing to the installed engine. That directory must be on your `PATH`. If it is not writable, the installer prints an `alias` suggestion instead.
6. Unless `--dest` is set, creates or confirms the global store `~/.topicdock/` at the end (idempotent).

`--uninstall` reverses all of this: the skill directory, the TopicDock-managed command files, the rule block, and the symlink. Anything in your memory files outside the rule block is preserved. Uninstalling never deletes your topic database.

Where each client's skill and command file go (the `--client` values match the first column):

| Client | Skill directory | Command file | Sync hooks |
|---|---|---|---|
| `claude` | `~/.claude/skills/topicdock` | `~/.claude/commands/topicdock.md` | `~/.claude/settings.json` (`SessionStart` / `UserPromptSubmit` / `PostToolUse` / `Stop`; topicdock only) |
| `opencode` | `~/.config/opencode/skills/topicdock` | `~/.config/opencode/commands/topicdock.md` | V2 plugin `~/.config/opencode/plugins/topicdock/` (the stop guard rides the same plugin) |
| `cursor` | `~/.cursor/skills/topicdock` | none (the skill carries the entry) | `~/.cursor/hooks.json` (five flat events; topicdock only; still no pre-prompt sync pointer) |
| `grok` | `~/.grok/skills/topicdock` | none (the skill carries the entry) | — |
| `codex` | `<cwd>/.agents/skills/topicdock` | none (the skill carries the entry) | — |
| `trae` | `~/.trae/skills/topicdock` | `~/.trae/commands/topicdock.md` | `~/.trae/hooks.json` (`SessionStart` + `UserPromptSubmit` + `PostToolUse` + `Stop`) |
| `trae-cn` | `~/.trae-cn/skills/topicdock` | `~/.trae-cn/commands/topicdock.md` | `~/.trae-cn/hooks.json` (`SessionStart` + `UserPromptSubmit` + `PostToolUse` + `Stop`) |

Notes:

- Installing or uninstalling `cursor` (or `all`) automatically cleans up any older TopicDock-managed `~/.cursor/commands/topicdock.md`. Files of yours with that name are left untouched, and in `--dest` mode the cleanup only touches `<dest>/cursor/commands`.
- The Codex skill directory is the only project-level shared root, `<cwd>/.agents/skills/topicdock`. The rule block in `<cwd>/AGENTS.md` is shared by `opencode` and `codex`; the `<cwd>/.trae/rules/topicdock.md` block is shared by `trae` and `trae-cn`. Uninstalling any one of them checks the other clients in the same shared group and keeps or removes the block accordingly. The block in `<cwd>/CLAUDE.md` belongs to `claude` alone.
- `cursor` and `grok` use user-global rule files instead of `<cwd>/AGENTS.md`: `~/.cursor/rules/topicdock.mdc` (`alwaysApply: true`, loaded in every workspace) and `~/.grok/rules/topicdock.md`. Cursor wires the stop-guard hook set for topicdock (see the table above) but no pre-prompt sync pointer; grok wires no hooks. **Dedup:** when the cursor rule carries the TopicDock block and Grok CLI's cursor-rule compatibility is on (`GROK_CURSOR_RULES_ENABLED`, else `[compat.cursor] rules` in `~/.grok/config.toml`, default on), the grok file is not written because Grok CLI already loads the cursor rule; any unreadable or ambiguous setting fails safe toward writing it, and uninstalling `cursor` re-creates the grok rule. After changing `[compat.cursor] rules`, re-run `install.py --client grok`. A same-name file without the TopicDock markers is never overwritten (the installer prints a note and `--verify` fails); symlinked rule files stay symlinks; upgrades replace only the TopicDock block, and uninstall removes the file only when nothing of yours remains. Installing or uninstalling `cursor` also migrates a legacy cursor-owned block in `<cwd>/AGENTS.md` (stripped, or re-pointed at an installed `opencode` / `codex`); blocks owned by other clients are untouched. Under `--dest`, rules go to `<dest>/<client>/rules/`, the Grok config is read only from `<dest>/grok/config.toml`, the ambient env var is ignored, and the legacy migration is skipped.
- The `topicdock` symlink runs the `python3` found on your `PATH`, which must be ≥ 3.9. If your default `python3` is older than 3.9, or `~/.local/bin` is not on your `PATH`, invoke the engine with a specific Python ≥ 3.9 interpreter, for example `python3.11 <skill-dir>/scripts/topicdock.py <subcommand>`.
- TopicDock v1 targets macOS and Linux (the one-line installer is a bash script). On Windows, use the one-line install through WSL (Windows Subsystem for Linux), or install from source.

## Quickstart

A minimal loop: create a store, save a first topic, then mount and trace it.

```bash
# 1) Initialize a store (global = ~/.topicdock/, local = <cwd>/.topicdock/). Safe to repeat.
topicdock init --scope global

# 2) First save creates the topic: base_hop null means "new topic". This one creates C1 and A1.
topicdock save --stdin --json <<'EOF'
{
  "topic_id": "auth-refactor",
  "title": "Stateless JWT for the auth module",
  "base_hop": null,
  "session_id": "ses-01",
  "actor": "opencode/architect",
  "summary": "Settled on stateless JWT; started on the refresh endpoint",
  "next_focus": "Finish the refresh-token rotation logic",
  "mutations": [
    {"op": "create", "track": "C", "statement": "Use stateless JWT with refresh-token rotation",
     "evidence_status": "inferred", "basis": "The gateway has no shared session store"},
    {"op": "create", "track": "A", "state": "~", "statement": "Implement the /refresh endpoint",
     "basis": "Routing is done; rotation logic is still to write"}
  ]
}
EOF
# The JSON result has head_hop H001; its echo field is the anchor line:
# ⚓ TopicDock: auth-refactor (H001@<sha6> 新建 | +1[C] +1[A])

# 3) Later, from any client and any session: mount, then trace
topicdock use auth-refactor
topicdock trace auth-refactor C1
```

If the store does not exist yet, every command except `topicdock init` exits with code 3 (`UNINITIALIZED_STORE`). When you install with the one-line installer, the global store is already created for you, and `topicdock init` is idempotent anyway.

For your next save on this topic, set `base_hop` to `H001` and `base_sha` to the full `base_sha` returned by `topicdock use` or `topicdock save`.

### The `⚓` echo line

The `echo` field returned by `topicdock save` and `topicdock merge` is the authoritative source of the anchor line. It has three formats:

- **New topic:** `⚓ TopicDock: <id> (<head_hop>@<sha6> 新建 | +1[C] +1[R] +1[A])`. The `+n[track]` segments count the items created in each track.
- **Sealed-hop fallback:** `⚓ TopicDock: <id> (<old> 已封板 → 自动新建 <head_hop>@<sha6> | +1[C] +1[A])`. This appears when the previous head hop was sealed and the save automatically started a new hop.
- **Regular / amend / merge:** `⚓ TopicDock: <id> (<head_hop>@<sha6> | …)`. An `--amend` save includes an ` amend` segment. When nothing new was created, the line shows `无新增条目` ("no new items").

*Note: Engine runtime strings (`status`/`echo`/`hint`) and Markdown ledger protocol literals use fixed Chinese tokens.*

## Local Data & Privacy

All topic ledgers (`topics/<topic-id>.md`, `hops/hop-NNN.md`) and the derived SQLite index (`topicdock.db`) live 100% on your local disk — in `<cwd>/.topicdock/` for a project store, `~/.topicdock/` for the global store, or a custom local path configured via `topicdock init --path`. The `topicdock` engine uses only the Python standard library and makes zero network requests or telemetry uploads.

## FAQ

**Can I edit the Markdown files by hand?**
No. `topics/<id>.md` and `hops/hop-NNN.md` are written only by `topicdock`, and any manual edit counts as file corruption. TopicDock tries to restore the topic by replaying from `topicdock.db` and `hops/`. If that is impossible, or you changed the `topic_id`, the topic is removed. If you did edit something, run `topicdock doctor` right away.

**What happens if two agent windows save to the same topic at the same time?**
Neither overwrites the other. The window with the out-of-date base gets `STALE_BASE` (exit code 4). If its changes do not overlap the newer ones, it can resend on the new base and be absorbed. If they overlap, you choose between forking a new topic (`--fork-as`) and overwriting (`--force-merge`). See [Highlights & Core Concepts](#highlights--core-concepts).

**Will uninstalling delete my topics?**
No. Uninstall removes only the skill directory, the TopicDock-managed command files, the injected rule blocks, and the `topicdock` symlink. It never deletes your topic database.

**How do I use TopicDock on Windows?**
TopicDock v1 targets macOS and Linux. On Windows, run the one-line installer inside WSL, or install from source with `python3 scripts/install.py` (Python ≥ 3.9).

**Can I version-control or back up my `.topicdock/` store?**
The store is made of ordinary files, so any backup or sync tool works on it. `topicdock.db` is derived and can be rebuilt from the Markdown with `topicdock doctor --rebuild`. The `topics/` and `hops/` files are the source of truth, so back up the whole store directory. Linked artifacts (the `artifacts` entries) are path references to external documents, such as design or plan files, not copies of their contents inside the store, so a store backup holds the references and not those documents. Each store is independent, and only `topicdock` should write to a store, so do not manually mix or merge files from two store copies.

## Documentation

- [`SKILL.md`](tools/topicdock/SKILL.md): the resident rules and the complete workflow contract for the main agent
- [`references/markdown-spec.md`](tools/topicdock/references/markdown-spec.md): exact syntax of `topics/<id>.md` and `hops/hop-NNN.md`, escaping rules, and cold-rebuild invariants
- [`references/cli-contract.md`](tools/topicdock/references/cli-contract.md): all 13 top-level subcommands, JSON input/output schemas, exit codes `0–7`, the `STALE_BASE` absorption protocol, the sync-hook/probe contract, and the multi-client installer flags
- [`tools/knowledgedock/references/kd-cli-contract.md`](tools/knowledgedock/references/kd-cli-contract.md): the `knowledgedock` command contract — all 18 subcommands, flags, JSON schemas, and exit codes
- [`README.zh-CN.md`](README.zh-CN.md): this page in Simplified Chinese
