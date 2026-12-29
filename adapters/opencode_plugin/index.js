// topicdock:plugin-managed
// TopicDock OpenCode V2 thin plugin (design M8/C3; M3 co-migration).
//
// Fail-open by contract: any TopicDock error must never block the user's
// prompt, the model call, or turn completion.
//
// Delivery is version-gated on `ctx.app?.version`: parsed semver >= 2.3.0
// writes ONLY `event.metadata.topicdock_pointer` (+ `topicdock_nudge` when the
// probe returned one) in the prompt hook — `event.prompt.text` is never
// touched, so pointer blocks cannot leak into the persisted chat bubble — and
// `ctx.session.hook("context")` attaches those values to outbound user
// messages via shallow copies (exact full-value dedup, source objects/arrays
// never mutated, zero subprocess/IPC). Older builds OR missing/unparseable
// `ctx.app.version` fall back to the legacy `event.prompt.text` append (nudge
// then pointer, blank-line separated, each <= 600 chars) so pointers are never
// silently dropped.
//
// The prompt hook runs ONE bounded argv-only probe (`probe --session-id <sid>
// --client opencode [--stamp-turn] --format json`) via execFile (500ms
// timeout, fail-open) and caches `turn_started_at` in a bounded in-memory Map
// (cap 256, FIFO). Passive nudges ride the probe JSON `nudge` field ->
// metadata/legacy delivery; OpenCode never receives synthetic nudge messages.
//
// Turn-end stop guard (active unless plugin-config.json carries
// `stop_guard: false` or TOPICDOCK_STOP_GUARD disables it) registers BOTH
// `ctx.session.hook("experimental.idle")` (inside try/catch: undocumented on
// some builds) AND a detached `ctx.event.subscribe({types:
// ["session.execution.succeeded"], signal})` async iteration (never awaited in
// setup); setup returns a cleanup function that aborts the controller. Both
// paths funnel into ONE shared handler with the dedup key
// `${sessionID}:${turnStartedAt}:${lastAssistantMessageID}` (handled map cap
// 512, FIFO) so dual firing yields exactly one stop-check + at most one
// synthetic; a follow-up turn has a new assistant message id and so a new key.
//
// Two OpenCode message shapes are kept distinct: the context HOOK event
// messages are ModelMessage-shaped (`role`/`content`/`parts`, attach path)
// while `ctx.session.context({sessionID})` returns Session.Message.Info
// records (`type: "user" | "synthetic" | "assistant"`, assistant parts in
// `content`, `snapshot.files`), with a bounded legacy fallback to
// `role`/`parts` when `type`/`content` are absent. A turn boundary is a
// genuine user record or a TopicDock stop-guard synthetic; other typed
// "synthetic" records (e.g. subagent completions) are skipped, so the
// boundary scan continues past them. Telemetry aggregates across all
// assistant records after that boundary: tool calls summed over every
// `type === "tool"` part, and files unioned from `snapshot.files` plus
// write/edit/patch tool parts (state/input or part/input path fields, or
// `state.input.patchText` header paths for the patch tool), normalized
// against the project root (`ctx.location.project.directory`, falling back
// to `ctx.location.directory`): relative edit paths resolve against the
// session location directory and absolute paths under the anchor become
// anchor-relative. Parentage must be proven via `ctx.session.get` (existing
// session with `parentID === undefined`) before ANY probe/guard activity;
// lookup failure or missing session fails open.
import { execFile } from "node:child_process";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { Plugin } from "@opencode/plugin";

const POINTER_LIMIT = 600;
const PROBE_TIMEOUT_MS = 500;
const PROBE_MAX_BUFFER = 65536;
const TURN_STAMP_LIMIT = 256;
const HANDLED_KEY_LIMIT = 512;
const IDLE_RACE_YIELD_MS = 150;
const STOP_GUARD_DESCRIPTION = "TopicDock: 检查是否需要保存本轮进展";
const STOP_GUARD_METADATA_KEY = "topicdock_stop_guard";
const METADATA_BLOCK_KEYS = ["topicdock_pointer", "topicdock_nudge"];
const MIN_METADATA_VERSION = [2, 3, 0];
const EDIT_TOOL_NAMES = new Set([
  "write", "edit", "patch", "multiedit", "notebookedit",
  "apply_patch", "applypatch",
]);
const PATCH_TOOL_NAMES = new Set(["patch", "apply_patch", "applypatch"]);

/** Host-import-free pure helper (QS2): append one normalized pointer block.
 *
 * Returns the prompt unchanged when stdout is empty/whitespace, or when it
 * exceeds the 600-char cap the hook itself enforces (defensive drop, never
 * injects oversized bytes). */
export function appendPointer(promptText, probeStdout) {
  if (typeof promptText !== "string") return promptText;
  const pointer = typeof probeStdout === "string" ? probeStdout.trim() : "";
  if (!pointer || pointer.length > POINTER_LIMIT) return promptText;
  return promptText + "\n\n" + pointer;
}

/** Host-import-free pure helper: trimmed non-empty block <= limit, else "". */
export function normalizeBlock(value) {
  if (typeof value !== "string") return "";
  const block = value.trim();
  if (!block || block.length > POINTER_LIMIT) return "";
  return block;
}

/** Host-import-free pure helper: legacy prompt append combining nudge then
 * pointer (matches prompt-submit order), blank-line separated. */
export function appendLegacyDelivery(promptText, pointer, nudge) {
  if (typeof promptText !== "string") return promptText;
  let out = appendPointer(promptText, nudge);
  out = appendPointer(out, pointer);
  return out;
}

/** Host-import-free pure helper: parse `v?major.minor.patch` prefix. */
export function parseVersion(version) {
  if (typeof version !== "string") return null;
  const match = /^v?(\d+)\.(\d+)\.(\d+)/.exec(version.trim());
  if (!match) return null;
  return [Number(match[1]), Number(match[2]), Number(match[3])];
}

/** Host-import-free pure helper: metadata delivery requires semver >= 2.3.0. */
export function supportsMetadataDelivery(version) {
  const parsed = parseVersion(version);
  if (!parsed) return false;
  const [major, minor, patch] = parsed;
  const [reqMajor, reqMinor, reqPatch] = MIN_METADATA_VERSION;
  if (major !== reqMajor) return major > reqMajor;
  if (minor !== reqMinor) return minor > reqMinor;
  return patch >= reqPatch;
}

/** Host-import-free pure helper: kill switch semantics mirrored from the
 * hook kernel — disabled iff raw TOPICDOCK_STOP_GUARD is one of
 * "0"/"false"/"off"/"no"; unset/anything else keeps the guard enabled. */
export function stopGuardDisabledByEnv(env) {
  const source = env === undefined ? process.env : env;
  if (!source || typeof source !== "object") return false;
  const raw = String(source.TOPICDOCK_STOP_GUARD ?? "").trim().toLowerCase();
  return raw === "0" || raw === "false" || raw === "off" || raw === "no";
}

/** Read plugin-config.json beside index.js; null when missing/unreadable. */
function readPluginConfig() {
  try {
    const dir = dirname(fileURLToPath(import.meta.url));
    const config = JSON.parse(readFileSync(join(dir, "plugin-config.json"), "utf8"));
    const pythonBin = typeof config.python_bin === "string" ? config.python_bin : "";
    const hookScript = typeof config.hook_script === "string" ? config.hook_script : "";
    if (!pythonBin || !hookScript) return null;
    // stop_guard is optional: absent/undefined -> enabled; ONLY literal
    // boolean false disables the turn-end guard.
    const stopGuard = config.stop_guard !== false;
    return { pythonBin, hookScript, stopGuard };
  } catch {
    return null;
  }
}

/** Bounded probe: resolves within 500ms + epsilon ALWAYS — JSON stdout on
 * success, or "" on error/timeout (fail-open). */
function runProbe(config, sessionID, stampTurn) {
  return new Promise((resolve) => {
    try {
      const args = [
        config.hookScript,
        "probe",
        "--session-id", sessionID,
        "--client", "opencode",
      ];
      if (stampTurn) args.push("--stamp-turn");
      args.push("--format", "json");
      execFile(
        config.pythonBin,
        args,
        { timeout: PROBE_TIMEOUT_MS, maxBuffer: PROBE_MAX_BUFFER },
        (error, stdout) => resolve(error ? "" : String(stdout || "")),
      );
    } catch {
      resolve(""); // fail-open: never block the user's prompt
    }
  });
}

/** Parse the probe JSON line. Legacy calls tolerate a raw pointer line (older
 * stub/probe shape); metadata callers require parseable JSON. */
function parseProbeOutput(stdout, allowRawPointer) {
  const text = typeof stdout === "string" ? stdout.trim() : "";
  if (!text) return { pointer: "", nudge: "", turnStartedAt: null };
  try {
    const parsed = JSON.parse(text);
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      const stamp = Number(parsed.turn_started_at);
      return {
        pointer: normalizeBlock(parsed.pointer),
        nudge: normalizeBlock(parsed.nudge),
        turnStartedAt: Number.isFinite(stamp) && stamp > 0 ? stamp : null,
      };
    }
  } catch {
    /* fall through to legacy raw pointer tolerance */
  }
  if (allowRawPointer) {
    return { pointer: normalizeBlock(text), nudge: "", turnStartedAt: null };
  }
  return { pointer: "", nudge: "", turnStartedAt: null };
}

/** Bounded stop-check: stdin JSON, 500ms timeout, "" on error/timeout. */
function runStopCheck(config, sessionID, payload) {
  return new Promise((resolve) => {
    try {
      const child = execFile(
        config.pythonBin,
        [
          config.hookScript,
          "stop-check",
          "--session-id", sessionID,
          "--client", "opencode",
          "--stdin",
        ],
        { timeout: PROBE_TIMEOUT_MS, maxBuffer: PROBE_MAX_BUFFER },
        (error, stdout) => resolve(error ? "" : String(stdout || "")),
      );
      if (child && child.stdin) {
        child.stdin.on("error", () => {
          /* EPIPE etc. fail-open */
        });
        child.stdin.end(JSON.stringify(payload));
      }
    } catch {
      resolve(""); // fail-open: never block turn completion
    }
  });
}

/** Text carried by one content/parts item; "" for non-text shapes. */
function partText(item) {
  if (typeof item === "string") return item;
  if (item && typeof item === "object" && typeof item.text === "string") {
    return item.text;
  }
  return "";
}

/** Exact full-value dedup: true when any/joined body text contains `value`. */
function itemsContainValue(items, value) {
  let joined = "";
  for (const item of items) {
    const text = partText(item);
    if (!text) continue;
    if (text.includes(value)) return true;
    joined += (joined ? "\n" : "") + text;
  }
  return joined.includes(value);
}

/** Ordered, de-duplicated delivery values carried by message metadata. */
function metadataDeliveryValues(message) {
  const metadata = message && message.metadata;
  if (!metadata || typeof metadata !== "object" || Array.isArray(metadata)) {
    return [];
  }
  const values = [];
  for (const key of METADATA_BLOCK_KEYS) {
    const value = normalizeBlock(metadata[key]);
    if (value && !values.includes(value)) values.push(value);
  }
  return values;
}

/** Attach any missing values to one message copy; the source is never mutated. */
function attachValuesToMessage(message, values) {
  if (!values.length) return message;
  const suffixText = (missing) => missing.map((v) => "\n\n" + v).join("");
  if (typeof message.content === "string") {
    const missing = values.filter((v) => !message.content.includes(v));
    if (!missing.length) return message;
    return { ...message, content: message.content + suffixText(missing) };
  }
  if (Array.isArray(message.content)) {
    const missing = values.filter((v) => !itemsContainValue(message.content, v));
    if (!missing.length) return message;
    return {
      ...message,
      content: [
        ...message.content,
        ...missing.map((v) => ({ type: "text", text: "\n\n" + v })),
      ],
    };
  }
  if (Array.isArray(message.parts)) {
    const missing = values.filter((v) => !itemsContainValue(message.parts, v));
    if (!missing.length) return message;
    return {
      ...message,
      parts: [
        ...message.parts,
        ...missing.map((v) => ({ type: "text", text: "\n\n" + v })),
      ],
    };
  }
  return message;
}

/** Host-import-free pure helper: attach each user message's
 * `metadata.topicdock_pointer` / `metadata.topicdock_nudge` to its outbound
 * copy. Only `role === "user"` messages with valid non-empty <= 600-char
 * values are eligible; a value whose exact full string already appears in
 * the body is skipped (never a bare-prefix match). Content forms are
 * tolerated: string appended in place on the copy; array `content` / array
 * `parts` cloned with `{ type: "text", text: "\n\n" + value }` appended.
 * Source objects/arrays are never mutated. Returns `messages` unchanged when
 * nothing was attached. */
export function attachDeliveryToMessages(messages) {
  if (!Array.isArray(messages)) return messages;
  let changed = false;
  const next = messages.map((message) => {
    try {
      if (!message || typeof message !== "object") return message;
      if (message.role !== "user") return message;
      const values = metadataDeliveryValues(message);
      if (!values.length) return message;
      const updated = attachValuesToMessage(message, values);
      if (updated !== message) changed = true;
      return updated;
    } catch {
      return message;
    }
  });
  return changed ? next : messages;
}

/** Bounded FIFO map write (eviction cap pinned by callers). */
function rememberBounded(map, key, value, limit) {
  if (map.has(key)) map.delete(key);
  map.set(key, value);
  while (map.size > limit) {
    const oldest = map.keys().next().value;
    if (oldest === undefined) break;
    map.delete(oldest);
  }
}

/** Deterministic idempotent synthetic id derived from the dedup key. */
function syntheticIdForKey(key) {
  const digest = createHash("sha256").update(key).digest("hex").slice(0, 24);
  return `topicdock-stop-guard-${digest}`;
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function resolveEventSessionID(event) {
  if (!event || typeof event !== "object") return "";
  if (typeof event.sessionID === "string" && event.sessionID) {
    return event.sessionID;
  }
  if (event.data && typeof event.data.sessionID === "string" && event.data.sessionID) {
    return event.data.sessionID;
  }
  return "";
}

function locationMatches(ctx, event) {
  const ctxDir = ctx && ctx.location && ctx.location.directory;
  const evDir = event && event.location && event.location.directory;
  if (
    typeof ctxDir === "string" && ctxDir &&
    typeof evDir === "string" && evDir
  ) {
    return ctxDir === evDir;
  }
  return true; // missing location on either side is treated as matching
}

function extractBackgroundFlag(event) {
  const sources = [event, event && event.data];
  const keys = ["background_tasks", "backgroundTasks", "busy", "background"];
  for (const source of sources) {
    if (!source || typeof source !== "object") continue;
    for (const key of keys) {
      const value = source[key];
      if (!value) continue;
      if (Array.isArray(value)) {
        if (value.length > 0) return value;
        continue;
      }
      if (typeof value === "object") {
        if (Object.keys(value).length > 0) return value;
        continue;
      }
      return value;
    }
  }
  return undefined;
}

async function readSessionMessages(ctx, sessionID) {
  try {
    if (!ctx || !ctx.session || typeof ctx.session.context !== "function") {
      return [];
    }
    const result = await ctx.session.context({ sessionID });
    if (Array.isArray(result)) return result;
    if (result && Array.isArray(result.messages)) return result.messages;
    return [];
  } catch {
    return [];
  }
}

/** Session.Message.Info discriminator (surface B): primary field is `type`
 * ("user" | "synthetic" | "assistant"); legacy records without `type` fall
 * back to the `role` field. */
function recordKind(record) {
  if (!record || typeof record !== "object") return "";
  if (typeof record.type === "string" && record.type) {
    return record.type.toLowerCase();
  }
  if (typeof record.role === "string" && record.role) {
    return record.role.toLowerCase();
  }
  return "";
}

function isStopGuardMarker(record) {
  return !!(
    record &&
    record.metadata &&
    record.metadata[STOP_GUARD_METADATA_KEY] === true
  );
}

function findFinalAssistant(messages) {
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    if (recordKind(messages[i]) === "assistant") {
      return { message: messages[i], index: i };
    }
  }
  return null;
}

/** Assistant parts live in `content` on Session.Message.Info records;
 * `parts` is a bounded legacy fallback when `content` is absent. */
function assistantParts(record) {
  if (Array.isArray(record.content)) return record.content;
  if (typeof record.content === "string") {
    return [{ type: "text", text: record.content }];
  }
  if (record.content && Array.isArray(record.content.parts)) {
    return record.content.parts;
  }
  if (Array.isArray(record.parts)) return record.parts;
  return [];
}

function snapshotFileKeys(record) {
  const files = record && record.snapshot && record.snapshot.files;
  if (Array.isArray(files)) {
    return files.map((entry) =>
      typeof entry === "string" ? entry : JSON.stringify(entry)
    );
  }
  if (files && typeof files === "object") return Object.keys(files);
  return [];
}

/** A turn boundary is a genuine user record (typed or legacy role-only) or
 * a TopicDock stop-guard synthetic; any other synthetic record is skipped
 * and the downward boundary scan continues past it. */
function isTurnBoundaryRecord(record) {
  const kind = recordKind(record);
  if (kind === "user") return true;
  return kind === "synthetic" && isStopGuardMarker(record);
}

/** All assistant records in the final assistant run: every record after the
 * turn boundary (the turn spans multiple assistant steps). */
function collectTurnAssistantRecords(messages, finalAssistantIndex) {
  const upper = Math.min(finalAssistantIndex, messages.length - 1);
  let boundary = -1;
  for (let i = upper; i >= 0; i -= 1) {
    if (isTurnBoundaryRecord(messages[i])) {
      boundary = i;
      break;
    }
  }
  const records = [];
  for (let i = boundary + 1; i < messages.length; i += 1) {
    if (recordKind(messages[i]) === "assistant") records.push(messages[i]);
  }
  return records;
}

/** POSIX join/resolve of a relative path against an absolute base directory. */
function resolvePosixJoin(baseDir, relativePath) {
  const segments = [];
  for (const segment of (baseDir + "/" + relativePath).split("/")) {
    if (!segment || segment === ".") continue;
    if (segment === "..") segments.pop();
    else segments.push(segment);
  }
  return "/" + segments.join("/");
}

/** Anchor = project root when available, else the location directory. */
function locationAnchor(ctxLocation) {
  if (!ctxLocation || typeof ctxLocation !== "object") return null;
  const project = ctxLocation.project;
  if (
    project && typeof project === "object" &&
    typeof project.directory === "string" && project.directory
  ) {
    return project.directory;
  }
  if (typeof ctxLocation.directory === "string" && ctxLocation.directory) {
    return ctxLocation.directory;
  }
  return null;
}

/** Absolute path under the anchor becomes POSIX anchor-relative; an absolute
 * path outside the anchor keeps its absolute form. */
function anchorRelativeKey(absolutePath, ctxLocation) {
  const anchor = locationAnchor(ctxLocation);
  if (anchor && absolutePath.startsWith(anchor + "/")) {
    return absolutePath.slice(anchor.length + 1);
  }
  return absolutePath;
}

/** Edit/patch path key: RELATIVE paths (including "./" forms) resolve against
 * the session location directory (raw string kept when no location is
 * known), then absolute results are anchored against the project root. */
function normalizeEditPathKey(rawPath, ctxLocation) {
  if (rawPath.startsWith("/")) return anchorRelativeKey(rawPath, ctxLocation);
  const sessionDir =
    ctxLocation && typeof ctxLocation === "object" &&
    typeof ctxLocation.directory === "string" && ctxLocation.directory
      ? ctxLocation.directory
      : null;
  if (!sessionDir) return rawPath;
  return anchorRelativeKey(resolvePosixJoin(sessionDir, rawPath), ctxLocation);
}

/** snapshot.files entries are project-root-relative; only absolute entries
 * are re-anchored, everything else stays as given. */
function normalizeSnapshotKey(key, ctxLocation) {
  if (typeof key === "string" && key.startsWith("/")) {
    return anchorRelativeKey(key, ctxLocation);
  }
  return key;
}

/** First path-like field on an edit tool part: state.input.* then input.*,
 * each trying path / file_path / filePath in order. */
function editPartPathField(part, state) {
  const sources = [
    state && typeof state.input === "object" ? state.input : null,
    part.input && typeof part.input === "object" ? part.input : null,
  ];
  for (const source of sources) {
    if (!source) continue;
    for (const field of ["path", "file_path", "filePath"]) {
      const value = source[field];
      if (typeof value === "string" && value) return value;
    }
  }
  return "";
}

/** Column-0 patch headers inside patchText. "*** Move to:" contributes BOTH
 * the preceding "*** Update File:" source path and the move destination;
 * patch body lines (+/-/space/@@) and "*** End of ..." style lines never
 * match. Only state.input.patchText is scanned. */
function patchTextFileKeys(patchText) {
  if (typeof patchText !== "string") return [];
  const keys = [];
  let updateSource = null;
  for (const line of patchText.split("\n")) {
    let match = /^\*\*\* Update File:\s*(.+?)\s*$/.exec(line);
    if (match) {
      updateSource = match[1];
      keys.push(match[1]);
      continue;
    }
    match = /^\*\*\* Add File:\s*(.+?)\s*$/.exec(line);
    if (match) {
      keys.push(match[1]);
      continue;
    }
    match = /^\*\*\* Delete File:\s*(.+?)\s*$/.exec(line);
    if (match) {
      keys.push(match[1]);
      continue;
    }
    match = /^\*\*\* Move to:\s*(.+?)\s*$/.exec(line);
    if (match) {
      if (updateSource !== null) keys.push(updateSource);
      keys.push(match[1]);
    }
  }
  return keys;
}

/** File keys contributed by one record's edit tool parts. Path-bearing tools
 * (write/edit/multiedit/notebookedit) fall back to part.id then a
 * deterministic record/part key; patch tools (patch/apply_patch/applypatch)
 * parse state.input.patchText headers and contribute NOTHING when no header
 * parses (never inflating what snapshot.files may already cover). Parts
 * with state.status "error"/"failed" are skipped entirely. */
function editToolFileKeys(parts, recordIndex, ctxLocation) {
  const keys = [];
  for (let partIndex = 0; partIndex < parts.length; partIndex += 1) {
    const part = parts[partIndex];
    if (!part || typeof part !== "object") continue;
    const type = typeof part.type === "string" ? part.type.toLowerCase() : "";
    if (type !== "tool") continue;
    const name = typeof part.name === "string" ? part.name.toLowerCase() : "";
    if (!EDIT_TOOL_NAMES.has(name)) continue;
    const state = part.state && typeof part.state === "object" ? part.state : null;
    if (state && (state.status === "error" || state.status === "failed")) {
      continue;
    }
    const rawPath = editPartPathField(part, state);
    if (rawPath) {
      keys.push(normalizeEditPathKey(rawPath, ctxLocation));
      continue;
    }
    if (PATCH_TOOL_NAMES.has(name)) {
      // patch/apply_patch: paths come from state.input.patchText headers
      // only; zero parsed headers contribute zero keys (no id fallback).
      const patchText =
        state && state.input && typeof state.input.patchText === "string"
          ? state.input.patchText
          : "";
      for (const raw of patchTextFileKeys(patchText)) {
        keys.push(normalizeEditPathKey(raw, ctxLocation));
      }
      continue;
    }
    if (typeof part.id === "string" && part.id) {
      keys.push(part.id);
      continue;
    }
    keys.push(`record-${recordIndex}-part-${partIndex}`);
  }
  return keys;
}

function extractTurnTelemetry(messages, finalAssistant, ctxLocation) {
  const records = collectTurnAssistantRecords(messages, finalAssistant.index);
  let toolCalls = 0;
  const files = new Set();
  records.forEach((record, recordIndex) => {
    const parts = assistantParts(record);
    for (const part of parts) {
      if (!part || typeof part !== "object") continue;
      const type = typeof part.type === "string" ? part.type.toLowerCase() : "";
      if (type === "tool") toolCalls += 1;
    }
    for (const key of snapshotFileKeys(record)) {
      files.add(normalizeSnapshotKey(key, ctxLocation));
    }
    for (const key of editToolFileKeys(parts, recordIndex, ctxLocation)) {
      files.add(key);
    }
  });
  const texts = [];
  for (const part of assistantParts(finalAssistant.message)) {
    if (!part || typeof part !== "object") continue;
    const type = typeof part.type === "string" ? part.type.toLowerCase() : "";
    if (
      (type === "text" || type === "reasoning") &&
      typeof part.text === "string" &&
      part.text
    ) {
      texts.push(part.text);
    }
  }
  return {
    turnFilesChanged: files.size,
    turnToolCalls: toolCalls,
    lastAssistantMessage: texts.join("\n"),
  };
}

/** stop_hook_active: scanning from the end, a genuine typed user record is
 * false; a typed synthetic counts only when it is our stop-guard marker
 * (`metadata.topicdock_stop_guard === true`) while other synthetics are
 * skipped (legacy role-only user/synthetic records keep the marker-alone
 * discriminator). */
function latestUserStopHookActive(messages) {
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    const record = messages[i];
    if (!record || typeof record !== "object") continue;
    const kind = recordKind(record);
    if (kind !== "user" && kind !== "synthetic") continue;
    const marker = isStopGuardMarker(record);
    if (typeof record.type === "string" && record.type) {
      if (kind === "user") return false;
      if (marker) return true;
      continue; // non-guard typed synthetic: keep scanning upward
    }
    return marker; // legacy role-only discriminator
  }
  return false;
}

/** Race check: a genuine `type === "user"` record after the last assistant
 * record means a newer user prompt won the race. A trailing synthetic record
 * does NOT trigger the skip. */
function hasNewerUserMessage(messages, lastAssistantIndex) {
  if (lastAssistantIndex < 0) return false;
  for (let i = lastAssistantIndex + 1; i < messages.length; i += 1) {
    const record = messages[i];
    if (!record || typeof record !== "object") continue;
    const kind = recordKind(record);
    if (typeof record.type === "string" && record.type) {
      if (kind === "user") return true;
      continue;
    }
    if (kind === "user" && !isStopGuardMarker(record)) return true;
  }
  return false;
}

export default Plugin.define({
  id: "topicdock-sync",
  setup(ctx) {
    const setupConfig = readPluginConfig();
    const registerStopGuard = !setupConfig || setupConfig.stopGuard !== false;
    // Per-plugin-instance state (never module-global).
    const turnStamps = new Map(); // sessionID -> turn_started_at (cap 256)
    const handledKeys = new Map(); // dedup key -> true (cap 512)
    let disposed = false;

    const guardActive = () => {
      if (disposed) return false;
      if (stopGuardDisabledByEnv()) return false;
      const config = readPluginConfig();
      if (!config) return false;
      return config.stopGuard !== false;
    };

    async function handleTurnEnd(options) {
      try {
        if (!guardActive()) return;
        const sessionID =
          typeof options.sessionID === "string" ? options.sessionID : "";
        if (!sessionID) return;
        const config = readPluginConfig();
        if (!config) return;
        // Parentage must be PROVEN non-subagent: a session lookup failure or
        // missing session fails open entirely (no guard activity on an
        // unidentified subagent). parentID present means subagent.
        let session = null;
        try {
          if (!ctx.session || typeof ctx.session.get !== "function") return;
          session = await ctx.session.get({ sessionID });
        } catch {
          return;
        }
        if (!session || typeof session !== "object") return;
        if (session.parentID !== undefined) return;
        const messages = await readSessionMessages(ctx, sessionID);
        const finalAssistant = findFinalAssistant(messages);
        if (options.checkRace) {
          const lastIndex = finalAssistant ? finalAssistant.index : -1;
          if (hasNewerUserMessage(messages, lastIndex)) return;
        }
        const lastAssistantMessageID =
          (finalAssistant &&
            finalAssistant.message &&
            finalAssistant.message.id) ||
          options.eventId ||
          "";
        const stamp = turnStamps.get(sessionID);
        const stampPart = stamp === undefined ? "" : String(stamp);
        const dedupKey = `${sessionID}:${stampPart}:${lastAssistantMessageID}`;
        if (handledKeys.has(dedupKey)) return;
        rememberBounded(handledKeys, dedupKey, true, HANDLED_KEY_LIMIT);
        const telemetry = finalAssistant
          ? extractTurnTelemetry(messages, finalAssistant, ctx?.location)
          : { turnFilesChanged: 0, turnToolCalls: 0, lastAssistantMessage: "" };
        const payload = {
          session_id: sessionID,
          stop_hook_active: latestUserStopHookActive(messages),
          turn_files_changed: telemetry.turnFilesChanged,
          turn_tool_calls: telemetry.turnToolCalls,
          last_assistant_message: telemetry.lastAssistantMessage,
        };
        if (stamp !== undefined) payload.turn_started_at = stamp;
        if (options.background !== undefined) {
          payload.background_tasks = options.background;
        }
        const stdout = await runStopCheck(config, sessionID, payload);
        let parsed = null;
        const text = stdout.trim();
        if (text) {
          try {
            parsed = JSON.parse(text);
          } catch {
            parsed = null;
          }
        }
        if (
          !parsed ||
          typeof parsed !== "object" ||
          parsed.action !== "resume"
        ) {
          return;
        }
        const reason = typeof parsed.reason === "string" ? parsed.reason : "";
        try {
          if (ctx.session && typeof ctx.session.synthetic === "function") {
            await ctx.session.synthetic({
              id: syntheticIdForKey(dedupKey),
              sessionID,
              text: reason,
              description: STOP_GUARD_DESCRIPTION,
              metadata: { [STOP_GUARD_METADATA_KEY]: true },
              resume: true,
            });
          }
        } catch {
          /* synthetic failure must not throw out of the handler */
        }
      } catch {
        /* fail-open: turn-end handling never throws into the host */
      }
    }

    ctx.session.hook("prompt", async (event) => {
      try {
        const sessionID = event && event.sessionID;
        if (!sessionID) return;
        // Parentage must be PROVEN non-subagent: lookup failure, missing
        // session, or ctx.session.get absence fails open (skip entirely).
        let session = null;
        try {
          if (!ctx.session || typeof ctx.session.get !== "function") return;
          session = await ctx.session.get({ sessionID });
        } catch {
          return;
        }
        if (!session || typeof session !== "object") return;
        if (session.parentID !== undefined) return;
        // Engine bridge: installed absolute python + hook script paths;
        // missing/unreadable plugin-config.json fails open.
        const config = readPluginConfig();
        if (!config) return;
        const stampTurn = config.stopGuard && !stopGuardDisabledByEnv();
        const stdout = await runProbe(config, sessionID, stampTurn);
        const metadataPath = supportsMetadataDelivery(
          ctx && ctx.app && ctx.app.version
        );
        const parsed = parseProbeOutput(stdout, !metadataPath);
        if (parsed.turnStartedAt !== null) {
          rememberBounded(
            turnStamps,
            sessionID,
            parsed.turnStartedAt,
            TURN_STAMP_LIMIT
          );
        }
        if (metadataPath) {
          const base =
            event.metadata &&
            typeof event.metadata === "object" &&
            !Array.isArray(event.metadata)
              ? event.metadata
              : {};
          const next = { ...base };
          let wrote = false;
          if (parsed.pointer) {
            next.topicdock_pointer = parsed.pointer;
            wrote = true;
          }
          if (parsed.nudge) {
            next.topicdock_nudge = parsed.nudge;
            wrote = true;
          }
          if (!wrote) return;
          // event.prompt.text stays byte-identical (never persisted into chat).
          event.metadata = next;
          return;
        }
        const prompt = event && event.prompt;
        if (!prompt || typeof prompt.text !== "string") return;
        const appended = appendLegacyDelivery(
          prompt.text,
          parsed.pointer,
          parsed.nudge
        );
        if (appended !== prompt.text) prompt.text = appended;
      } catch {
        /* fail-open: never block the user's prompt */
      }
    });

    ctx.session.hook("context", async (event) => {
      try {
        if (!event || !Array.isArray(event.messages)) return;
        const next = attachDeliveryToMessages(event.messages);
        if (next !== event.messages) event.messages = next;
      } catch {
        /* fail-open: never block the model call */
      }
    });

    const idleHandler = async (event) => {
      try {
        if (!guardActive()) return;
        const sessionID = resolveEventSessionID(event);
        if (!sessionID) return;
        await handleTurnEnd({
          sessionID,
          eventId: event && (event.id || (event.data && event.data.id)),
          background: extractBackgroundFlag(event),
          checkRace: false,
        });
      } catch {
        /* fail-open */
      }
    };

    const succeededHandler = async (event) => {
      try {
        if (!guardActive()) return;
        if (!locationMatches(ctx, event)) return;
        const sessionID = resolveEventSessionID(event);
        if (!sessionID) return;
        await sleep(IDLE_RACE_YIELD_MS);
        if (!guardActive()) return;
        await handleTurnEnd({
          sessionID,
          eventId: event && (event.id || (event.data && event.data.id)),
          background: extractBackgroundFlag(event),
          checkRace: true,
        });
      } catch {
        /* fail-open */
      }
    };

    let controller = null;
    if (registerStopGuard) {
      // Path 1: experimental.idle — undocumented on some builds; registration
      // failure must not break the plugin.
      try {
        ctx.session.hook("experimental.idle", idleHandler);
      } catch {
        /* older build: idle hook unsupported */
      }
      // Path 2: detached event-stream subscription (AsyncIterable); never
      // awaited in setup. The returned cleanup aborts the controller.
      try {
        if (ctx.event && typeof ctx.event.subscribe === "function") {
          controller = new AbortController();
          const stream = ctx.event.subscribe({
            types: ["session.execution.succeeded"],
            signal: controller.signal,
          });
          void (async () => {
            try {
              for await (const event of stream) {
                if (disposed || controller.signal.aborted) break;
                await succeededHandler(event);
              }
            } catch {
              /* stream closed/aborted: fail-open */
            }
          })();
        }
      } catch {
        /* event stream unsupported: fail-open */
      }
    }

    return function cleanup() {
      disposed = true;
      if (controller) {
        try {
          controller.abort();
        } catch {
          /* ignore */
        }
      }
    };
  },
});
