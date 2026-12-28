# Legacy TopicDock Knowledge Format (read-only migration input contract)

This document is the **read-only input contract** for `knowledgedock migrate-topicdock` (formerly produced by the retired TopicDock `topicdock k` knowledge dimension). It records the legacy on-disk Markdown syntax exactly as emitted/parsed by the pre-split TopicDock `20_l2_codec.py` (pre-rename slice name; now `tools/topicdock/engine/codec.py`) KnowledgeCodec: frontmatter keys, ledger-indent section bodies, `典型例证` blocks, relation/origin lines, revision shards, and the tombstone/wrapper artifacts that migration reads but does not reproduce. `knowledgedock migrate-topicdock` never writes to the legacy source directory.

---

## 1. Legacy directory layout

```
~/.topicdock/
├── knowledge/<k_slug>.md          # one tutorial document per k_slug
├── k_revs/krev-<oid16>.md         # revision write-ahead shards (skipped metadata)
├── tombstones/index.json          # shared tombstone ledger (kind ∈ {knowledge, topic})
└── hops/hop-NNN.md                # hop headers may carry a knowledge_refs extension key
```

- `k_slug`: `^[a-z0-9][a-z0-9-]{0,63}$` (must match the file name).
- `krev-<oid16>.md`: `head_rev_oid[3:19]` = the 16 lowercase hex characters after the `v1:` prefix.
- Hop-header extension key `knowledge_refs`: `[{k_uid, k_slug, rev_oid, note}]` — a forward-compatible extension key **not** part of the 13-key `compute_hop_oid` hash. Migration does not consume hop bindings (`origin_topics`/`knowledge_refs` are reported as skipped metadata).
- `absorbed_uids` / `knowledge_absorbed` / `knowledge_edges` cross-document relations and the legacy DB tables (`knowledge_docs`, `knowledge_edges`, `knowledge_absorbed`, `knowledge_tombstones`, `knowledge_fts`, `topic_knowledge_refs`) are **not** part of the Markdown contract; `knowledgedock migrate-topicdock` reads only `knowledge/*.md` plus the parent store's tombstone/pending metadata.

---

## 2. `knowledge/<k_slug>.md` frontmatter (16 persisted keys)

```markdown
---
schema_version: 1
k_uid: "9f1c2a3b4d5e6f708192a3b4c5d6e7f8"
k_slug: bm25-and-fts5-recall
rev_seq: 3
title: "BM25 与 FTS5 分层召回机制"
domain: retrieval
aliases: ["BM25","FTS5"]
valid_for: "SQLite 启用 FTS5 的平台；检索工程实践"
head_rev_oid: "v1:<64-hex>"
parent_oids: ["v1:<64-hex>"]
ancestor_oids: ["v1:<64-hex>"]
absorbed_uids: []
sec_last_rev: {"S1": {"rev_oid": "v1:<64-hex>","rev_seq": 3}}
updated_at: 2026-12-01T10:00:00Z
last_actor: opencode/architect
last_model: "opencode-go/glm-5-3-flash"
---
```

| Field | Type / syntax | Semantics |
| --- | --- | --- |
| `schema_version` | int (always `1`) | `>1` triggered `UNSUPPORTED_SCHEMA_VERSION` in legacy `topicdock` |
| `k_uid` | JSON string, immutable 32-hex | lineage id (preserved as `k_uid` by migration) |
| `k_slug` | bare `^[a-z0-9][a-z0-9-]{0,63}$` | must match the file name; invalid legacy slugs are normalized with the original recorded in `legacy_slugs` |
| `rev_seq` | int, monotonic | revision number; `recover_uid` revival restarted at `max_rev_seq + 1` |
| `title` | JSON string, ≤60 chars | display title |
| `domain` | bare `^[a-z0-9][a-z0-9-]{0,31}$` | legacy domain; migration maps it to a normalized `category` (fallback `general`, logged) |
| `aliases` | JSON string array, ≤6 items each ≤20 chars | migrated to `tags` (default `[]`) |
| `valid_for` | JSON string, ≤120 chars | applicability boundary |
| `head_rev_oid` | JSON string `"v1:<64-hex>"` | authoritative `compute_krev_oid` of the revision |
| `parent_oids` | JSON string array | position-independent Merkle lineage (first parent = base revision) |
| `ancestor_oids` | JSON string array, ≤16 entries | deduped ancestor chain |
| `absorbed_uids` | JSON string array | k_uids merged away into this doc (skipped metadata) |
| `sec_last_rev` | JSON object `{sec_id: {"rev_oid": str, "rev_seq": int}}` | per-section last revision (skipped metadata) |
| `updated_at` | bare UTC timestamp | revision timestamp |
| `last_actor` | bare string | acting principal |
| `last_model` | JSON string | optional model id |

Unknown frontmatter keys were preserved verbatim by the legacy parser; `summary` is **not** a frontmatter key — it lives on the `## 1.` body line below. `aliases` and `absorbed_uids` were rendered sorted + deduped.

### 2.1 `relations` and `origin_topics` (body sections, not frontmatter)

`relations` are parsed from `## 3. ### 关联知识边 (Semantic Relations)` lines:
`- [<type>] <target_slug> (<target_k_uid 32hex>)[ — <note>]`
where `<type>` matched `^[a-z0-9_]+$` (write-time whitelist for newly added pairs: `requires`, `extends`, `contrasts`, `related`), `target_slug` is `\S+`, and the optional note is ≤120 chars. Migration converts surviving `relations` into a `> [!补充]` cross-link block of `[[target-slug]]` links and reports unresolvable targets in the coverage oracle.

`origin_topics` are parsed from `## 3. ### 冻结来源锚点 (Frozen Origin Topics)` lines:
`- <topic_id> (<topic_uid 32hex>)[ — <≤120-char summary>]`
(legacy skipped metadata for migration).

---

## 3. Body sections (exact protocol literals)

```markdown
## 1. 知识脉络总纲 (Pedagogical Spine)
- 核心定论 (Summary): <≤120 字一句话总纲>
- 章节脉络 (Chapters):
  - [S1] BM25 的直觉与算式 (mechanism) — 从词频到打分，一个算例讲透

## 2. 专题教程正文 (Tutorial Chapters)

### [S1] (role=mechanism) BM25 的直觉与算式
- 核心洞察: <≤80 字单节洞见>
- 正文: <首行>
  <2 空格缩进续行；正文内的空续行也渲染为 2 空格缩进空行>
- 典型例证 1: <标题>
  - 场景: <场景>
  - 结论: <结论>

## 3. 知识关系与溯源锚点 (Relations & Frozen Provenance)

### 关联知识边 (Semantic Relations)
- [related] fts5-query-languages (<target_k_uid 32hex>) — <≤120 字说明>

### 冻结来源锚点 (Frozen Origin Topics)
- <topic_id> (<topic_uid 32hex>) — <≤120 字来源摘要>
```

The Chinese labels above (`知识脉络总纲`, `核心定论 (Summary): `, `章节脉络 (Chapters):`, `专题教程正文`, `核心洞察: `, `正文: `, `典型例证 N: `, `场景: `, `结论: `, `知识关系与溯源锚点`, `关联知识边`, `冻结来源锚点`) are **exact legacy protocol literals** — migration parses them verbatim, never translated.

- **Section heading regex**: `^### \[([A-Za-z0-9_]+)\] \(role=([A-Za-z0-9_-]+)\) (.*)$` — `sec_id ∈ [A-Za-z0-9_]+`, `role ∈ [A-Za-z0-9_-]+` (e.g. `mechanism`, `principle`, `pitfall`, `mental_model`).
- `summary`: `- 核心定论 (Summary): <text>` inside `## 1.`; the `章节脉络 (Chapters)` list repeats `  - [<sec_id>] <title> (<role>) — <insight>` (informational mirror — the authoritative section list is the `## 2.` heading sequence).
- **Ledger-indent body codec** (`- 正文: `):
  - The first body line is `- 正文: <first line>` (note the trailing space when the first line is empty — the legacy parser matched the raw line prefix, not the stripped line).
  - Continuation lines are uniformly indented by **2 spaces**; a continuation line starting with `#`, `-`, or `\` is escaped with a leading `\` on render, and the leading `\` is removed on parse.
  - A body-internal empty line is rendered as a two-space-indented blank line; a structural blank line stays unindented — the two are strictly distinguished on parse.
  - Body text has **no length cap**; internal newlines are preserved as continuation lines.
- **`典型例证` blocks** (0–2 per section, ≤800 total chars per section):
  - `- 典型例证 <N>: <title>` (`N` starts at 1), followed by `  - 场景: <scenario>` and `  - 结论: <takeaway>`; all three are flattened to single lines on render.
  - A section with `role == "mechanism"` was required by legacy validation to carry at least one example.
- **Legacy write-time guards** (`validate_knowledge_doc`, `INVALID_INPUT` exit 7): sections 1..8 (target 3–6; >8 rejected); section `title` ≤36 chars, `insight` ≤80 chars; doc `title` ≤60, `summary` ≤120, `valid_for` ≤120, aliases ≤6 × ≤20; `sec_id` / `role` charset checked on the raw payload value (no `strip()`); relation note / origin summary ≤120.
- **17-key revision hash** `compute_krev_oid(doc)` = `"v1:" + sha256(b"topicdock-krev-oid:v1\0" + canonical-json)` where `canonical-json` = `json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))` over the normalized `parse(render(doc))`; keys: `v`, `k_uid`, `rev_seq`, `title`, `domain`, `aliases` (sorted, deduped), `summary`, `valid_for`, `parent_oids`, `absorbed_uids` (sorted, deduped), `relations` (sorted by `(type, target_uid)`, each `{type, target_uid, note}`), `origin_topic_uids` (sorted set), `section_order`, `updated_at`, `last_actor`, `last_model`, `sections` (each `{sec_id, title, role, insight, body, examples[{title, scenario, takeaway}]}`). All slug/binding references are excluded, so the oid is position-independent.

---

## 4. `k_revs/krev-<oid16>.md` revision shards (skipped metadata)

- File name: `krev-` + `head_rev_oid[3:19]` + `.md`.
- First line: `<!-- topicdock-krev: <canonical-json> -->` — `json.dumps(header, ensure_ascii=False, sort_keys=True, separators=(",", ":"))` with escaping `--` → `-\u002d`, then `<` → `\u003c`, `>` → `\u003e`.
- Header keys: `v`, `k_uid`, `k_slug`, `rev_seq`, `head_rev_oid`, `base_rev_oid`, `title`, `domain`, `aliases`, `summary`, `valid_for`, `parent_oids`, `ancestor_oids`, `absorbed_uids`, `sec_last_rev`, `updated_at`, `last_actor`, `last_model`, `relations`, `origin_topics`.
- Followed by `# Knowledge Revision <oid16>` and the complete section set in the same `### [S] (role=…) …` block syntax.
- Shards were write buffers (GC kept only those referenced by the undo window). `knowledgedock migrate-topicdock` does **not** import them and reports `k_revs` in `skipped_metadata`.

---

## 5. Shared legacy artifacts read by migration (never modified)

- **Tombstones** (`tombstones/index.json`): `{"v": 1, "tombstones": {uid: entry}}` with each entry exactly `{kind, slug, deleted_at, max_rev_seq, last_rev_oid, covered_oids, absorbed_uids, merged_into_uid}` and `kind ∈ {knowledge, topic}`. Delete-Wins for a legacy doc: `head_rev_oid ∈ covered_oids` or `rev_seq <= max_rev_seq`; a merge entry with non-empty `merged_into_uid` rerouted adoption. Reported as `tombstones` in `skipped_metadata`.
- **Amend crash-window record** (`.topicdock-amend-pending.json`): topic amends keep `{"hop_id", "expected_sha"}`; a legacy joint Topic+Knowledge amend (or standalone `topicdock k save --amend`) appended `"k_entries": [{"k_slug", "k_uid", "old_rev_oid", "new_rev_oid", "expected_md_sha"}]` (empty `hop_id`/`expected_sha` marked a knowledge-only amend). Only a non-empty `k_entries` makes the record a legacy knowledge journal; stripped `topicdock` relocates it post-commit to `.topicdock-amend-pending-legacy.json` (then `-legacy-2.json`, …).
- **Deletion crash-window record** (`.topicdock-tombstone-pending.json`, strict `v: 2`): legacy knowledge ops were `k_delete` (`deleted_uids`) and `k_merge` (`dst_k_uid`, `dst_slug`, `new_rev_oid`, `old_dst_md_path`, `old_dst_md`, `old_dst_md_sha`, `new_dst_md_sha`, `new_krev_path`, `created_krev`, `new_krev_sha`, `deleted_uids`, `ledger`, `deferred`); `import_propagate` knowledge plan items are `{kind: "knowledge", uid, slug, action: unlink|quarantine, md_path, expected_md_sha}` (a missing `kind` counted as knowledge). Stripped `topicdock` relocates such journals to `.topicdock-tombstone-pending-legacy.json` (then `-legacy-2.json`, …) before consumption; `-legacy*` names are the surviving pending-journal evidence for migration's C6 refusal predicate.

---

## 6. Skipped-metadata inventory reported by `knowledgedock migrate-topicdock`

`skipped_metadata` explicitly lists the legacy metadata not carried into the native KnowledgeDock format: `k_revs` (revision shards), `absorbed_uids` (and `knowledge_absorbed` closure), `origin_topics` (frozen topic provenance), and `tombstones` (`kind: "knowledge"` tombstone entries in `tombstones/index.json`). `sec_last_rev` and `last_model` are likewise legacy-only; `aliases` map to `tags`, `domain` maps to a normalized `category`, `relations` become `> [!补充]` `[[target-slug]]` links, and status maps to `curated` by default (`raw` for `--mark-raw` slugs).
