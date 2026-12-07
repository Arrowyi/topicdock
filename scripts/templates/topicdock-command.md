---
description: "TopicDock topic memory entry — with no arguments, list available topics and guide mounting/creation; with an argument, mount that topic, open the knowledge dimension (`k` / `知识`) directly, or read/mount a knowledge doc (`看 <序号>` integrated full read, `看 <序号>.<节号>` single section, `聊 <序号>` focused deep-dive). Keywords: topic memory / 主题记忆, continue <id|index> / 继续 <id|序号>, delete <index> / 删 <序号>, knowledge / 知识, read <index> / 看 <序号>, chat <index> / 聊 <序号>."
---
<!-- topicdock:command-managed -->

# /topicdock: TopicDock Topic Mount

The user invoked the `/topicdock` command; the text appended after the command is: $ARGUMENTS

## 1. Check the arguments first

Evaluate the knowledge-subspace branches below BEFORE the normal topic-id judgment.

- **Exactly `k` or `知识`, with nothing appended after it** — knowledge-library overview: call `td k list` and present the two-layer domain-grouped list it returns. Below the list, in natural language:
  - Always write: "Reply `看 <序号>` to read a knowledge tutorial in full (or `看 <序号>.<节号>` for a single section), or reply `聊 <序号>` to mount it for a focused deep-dive."
  - Always write: "Reply `删 <序号>` if you want a knowledge doc removed: I will first show a deletion preview via `td k delete <序号> --dry-run`, and will execute `td k delete <k_slug> --yes` only after you explicitly reply with that doc's full k_slug."
  - Only when further pages exist: "Reply 'next page' / 『下一页』 to see more, or reply 'all' / 『全部』 to list every doc at once." Do not write this line when there is only one page.
  - Always write: "You may also filter the list by domain (reply `只看 <领域>`) or give keywords directly, and I will list only the matching knowledge docs."
- **`看 <序号|k_slug>`** (a reply after a knowledge list, or `看` with a doc selector appended to the command) — whole-doc integrated read: call `td k view <selector> --with-extensions --export-reader-auto` in ONE call, then present per the returned `extensions_mode`:
  - `inline` → full main doc + separator + full companion docs, coherently in one pass.
  - `fused` → the engine already wrote the temporary reader file: present the full main doc + a prominent extensions summary list + `exported_reader_path` (this is the sole explicit exception to integral coherent reading).
  - `none` / `degraded` → the full main doc (plus any `warnings[]` when degraded).
  Hard rules (same as the integral mount below): never compress into a summary, never expose machine labels such as `[S1] (role=...)` or credential noise, never invite section-by-section reading. If the title/summary or a legacy doc introduces unexplained core acronyms before the body expands them, prepend a short labeled `术语速览` note without altering stored text.
- **`看 <序号>.<节号>`** — single-section read: call `td k view <index>.<sec>` WITHOUT any extension flags and present just that section.
- **`聊 <序号>`** — mount for focused deep-dive / continuous authoring: call `td k use <序号>`, present the full tutorial in one coherent pass, then stay in continuous authoring mode. Auto-save ONLY whitelisted local edits on the mounted doc — `upsert_section` / `reorder_sections` / `patch_meta` restricted to `{title, summary, valid_for, aliases}` — always with the mandatory `(base_rev_oid, base_sha)` CAS (on a `STALE_BASE` conflict, re-read and re-diff on the fresh base, never overwrite) and echo `⚓ TopicDock-K:` after each save. Any edit touching `relations` / `absorbed_uids` / `origin_topics` / `delete_section`, or creating a new doc or an `extends` companion, requires explicit user confirmation first.
- **`k <序号|k_slug>` or `知识 <序号|k_slug>`, where the sub-argument is a pure list index (e.g. `1`) or a single k_slug shape** — integral full-text mount: call `td k use <selector>` (this mounts the whole tutorial and returns its CAS credentials), then present the ENTIRE tutorial in ONE coherent pass — background through mechanism through boundary, the full text with all its worked examples. Hard rules:
  - Never compress the tutorial into a summary; the user reads the complete text.
  - Never expose machine labels such as `[S1] (role=...)` or credential noise (k_uid / base_sha lines).
  - Never invite the user to read the tutorial section by section — the underlying per-section structure serves only local patches and per-client consolidation; after the mount succeeds the user may directly ask follow-up questions or deepen the discussion.
- **`k <关键词...>` or `知识 <关键词...>`** — anything after `k` / `知识` that is neither a pure index nor a single k_slug shape, or explicit query words — knowledge search: call `td k match --query <kw> ...` with the given keywords, present the matched knowledge cards it returns, and guide the user to reply `看 <k_slug>` to read one of them in full.
- **Otherwise, a topic `<id|序号>`** (a topic id such as `auth-refactor`, or a list index such as `3`) — **mount directly**: call `td use <id|序号> --trace auto`, treat the returned ledger body as the current context, then continue the conversation per the `topicdock` skill's three-pillar workflow (Read / Trace / Write — see the skill's `SKILL.md`); this template does not repeat the workflow details.
- **No appended arguments at all** — follow the **no-argument guidance flow** below.

## 2. No-argument guidance flow

Call `td use` (without arguments) and `td k list --page-size 1` (this still reports the knowledge-library total) in the same turn. Present the topic situation to the user based on the `td use` result:

1. **0 topics in the store**: tell the user there is no topic yet and ask what subject this session should work on; then, per the `SKILL.md` Write workflow, save the first topic with `base_hop: null` (`td save`), and echo the ⚓ line at the end of the reply after creation succeeds.
2. **Exactly 1 topic in the store**: show no list; mount that topic directly and display the ledger body.
3. **2 or more topics in the store**: show the first page of the list — list rows on top, format `序号 | 标题 | id | 更新时间`; operation hints below the list, in natural language, **converged to the list's actual state** (omit items that do not apply):

   - Always write: "Reply with an index to mount the corresponding topic."
   - Always write: "Reply `删 <序号>` (delete <index>) if you want a topic removed: I will first show a deletion preview, and will execute only after you explicitly reply with that topic's full topic_id." (On receiving `删 <序号>`: first call `td delete <id> --dry-run` and show the preview; after the user explicitly replies with that topic_id, execute `td delete <topic_id> --yes`.)
   - Only when further pages exist: "Reply 'next page' / 『下一页』 to see more, or reply 'all' / 『全部』 to list every topic at once." Do not write this line when there is only one page.
   - Always write: "You may also give keywords directly, and I will list only the matching topics." (On receiving keywords, filter by them and re-list.)

When the knowledge-library call reports more than 0 knowledge docs, append ONE entry line at the very bottom of the reply, below the topic-list operation hints: "📚 知识库共 N 篇常青教程——回复 k 查看知识列表，或回复 k <序号> 整篇阅读对应知识" (N = the actual total; with 0 docs, omit the line or write one brief note that the knowledge library is still empty). When the user's next reply is `k`, `知识`, or `k <序号>`, go directly into the matching knowledge flow in section 1 above.

The list is for selection and deletion only. After mounting succeeds, continue per the `SKILL.md` three-pillar workflow.
