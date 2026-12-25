// experiencedock:plugin-managed
// ExperienceDock OpenCode V2 thin plugin (design C4/F2/AC7; C5 silent hooks).
//
// Fail-open by contract: any ExperienceDock error must never block the user's
// prompt or the model call. `ctx.session.hook("prompt")` probes the bounded
// read-only hook and, on a valid pointer, writes ONLY
// `event.metadata.experiencedock_pointer` — `event.prompt.text` is never
// modified, so pointer blocks cannot leak into the persisted user chat bubble.
// `ctx.session.hook("context")` attaches that pointer to outbound user
// messages via shallow copies (source message objects are never mutated),
// exact full-pointer dedup, and zero subprocess/session IPC. Child/subagent
// sessions (`session.parentID !== undefined`) are skipped. Other-product
// pointer blocks (`[TopicDock sync]` lines) and existing `[ExperienceDock]`
// blocks are stripped from the prompt text BEFORE probing. The bounded hook
// runs argv-only via execFile with `{prompt, cwd}` written through
// `child.stdin.end(...)`, and the awaited promise settles within 500ms
// (fail-open -> no metadata). Empty/oversized stdout leaves the event
// untouched.
import { execFile } from "node:child_process";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { Plugin } from "@opencode/plugin";

const POINTER_LIMIT = 400;
const PROBE_TIMEOUT_MS = 500;
const PROBE_HARD_DEADLINE_MS = 400;

const ED_BLOCK_RE = /\[ExperienceDock\][\s\S]*?\[\/ExperienceDock\]/g;
const TSYNC_LINE_RE = /^[^\S\r\n]*\[TopicDock sync\].*$/gm;
const ED_STRAY_LINE_RE = /^[^\S\r\n]*\[\/?ExperienceDock\].*$/gm;

/** Host-import-free pure helper: remove cross-product / existing pointer blocks. */
export function stripPointerBlocks(text) {
  if (typeof text !== "string") return "";
  return text
    .replace(ED_BLOCK_RE, " ")
    .replace(TSYNC_LINE_RE, " ")
    .replace(ED_STRAY_LINE_RE, " ");
}

/** Host-import-free pure helper: trimmed non-empty pointer <= limit, else "". */
export function normalizePointer(value) {
  if (typeof value !== "string") return "";
  const pointer = value.trim();
  if (!pointer || pointer.length > POINTER_LIMIT) return "";
  return pointer;
}

/** Read plugin-config.json beside index.js; null when missing/unreadable. */
function readPluginConfig() {
  try {
    const dir = dirname(fileURLToPath(import.meta.url));
    const config = JSON.parse(readFileSync(join(dir, "plugin-config.json"), "utf8"));
    const pythonBin = typeof config.python_bin === "string" ? config.python_bin : "";
    const hookScript = typeof config.hook_script === "string" ? config.hook_script : "";
    if (!pythonBin || !hookScript) return null;
    return { pythonBin, hookScript };
  } catch {
    return null;
  }
}

/** Resolve the directory the prompt belongs to.
 *
 * The OpenCode V2 prompt hook event carries only sessionID/messageID/prompt/
 * metadata/delivery — no directory — while process.cwd() is the shared
 * background service's dir. The session fetched via ctx.session.get() is the
 * source of truth: `location.directory` is the published LocationRef field.
 * TOLERANT READ (to be verified against the live OpenCode host post-acceptance):
 * `session.directory` (published Session schema) then the legacy event fields
 * then process.cwd() keep the previous last-resort behavior. */
function resolveCwd(event, session) {
  const candidates = [
    session && session.location && session.location.directory,
    session && session.directory,
    event && event.cwd,
    event && event.directory,
    event && event.worktree,
    event && event.projectRoot,
    event && event.properties && event.properties.cwd,
    event && event.prompt && event.prompt.cwd,
  ];
  for (const candidate of candidates) {
    if (typeof candidate === "string" && candidate) return candidate;
  }
  try {
    return process.cwd();
  } catch {
    return "";
  }
}

/** Bounded engine probe: resolves within 500ms ALWAYS — with the pointer
 * stdout on success, or "" on error/timeout (fail-open, no metadata). */
function runProbe(config, promptText, cwd) {
  return new Promise((resolve) => {
    let settled = false;
    let timer = null;
    const finish = (value) => {
      if (settled) return;
      settled = true;
      if (timer) {
        clearTimeout(timer);
        timer = null;
      }
      resolve(value);
    };
    try {
      const child = execFile(
        config.pythonBin,
        [config.hookScript, "prompt-submit", "--client", "opencode", "--stdin"],
        { timeout: PROBE_TIMEOUT_MS, maxBuffer: 65536 },
        (error, stdout) => finish(error ? "" : String(stdout || "")),
      );
      try {
        timer = setTimeout(() => {
          try {
            child.kill("SIGKILL");
          } catch {
            /* ignore */
          }
          finish("");
        }, PROBE_HARD_DEADLINE_MS);
        if (timer && typeof timer.unref === "function") timer.unref();
      } catch {
        /* timer failure still leaves execFile timeout bound */
      }
      if (child.stdin) {
        child.stdin.on("error", () => {
          /* EPIPE etc. fail-open */
        });
        child.stdin.end(JSON.stringify({ prompt: promptText, cwd }));
      }
    } catch {
      finish(""); // fail-open: never block the user's prompt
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

/** Exact full-pointer dedup: true when any/joined body text contains `pointer`. */
function itemsContainPointer(items, pointer) {
  let joined = "";
  for (const item of items) {
    const text = partText(item);
    if (!text) continue;
    if (text.includes(pointer)) return true;
    joined += (joined ? "\n" : "") + text;
  }
  return joined.includes(pointer);
}

/** Host-import-free pure helper: attach each user message's
 * `metadata.experiencedock_pointer` to its outbound copy.
 *
 * Only `role === "user"` messages with a valid non-empty <= 400-char pointer
 * are eligible; a message whose body already contains that exact full pointer
 * is skipped (never a bare `[ExperienceDock]` substring match, so user prose
 * quoting an old block still receives the new pointer). Content forms are
 * tolerated: string appended in place on the copy; array `content` / array
 * `parts` cloned with `{ type: "text", text: "\n\n" + pointer }` appended.
 * Source message objects and arrays are never mutated. Returns `messages`
 * unchanged when nothing was attached. */
export function attachPointerToMessages(messages) {
  if (!Array.isArray(messages)) return messages;
  let changed = false;
  const next = messages.map((message) => {
    try {
      if (!message || typeof message !== "object") return message;
      if (message.role !== "user") return message;
      const metadata = message.metadata;
      if (!metadata || typeof metadata !== "object") return message;
      const pointer = normalizePointer(metadata.experiencedock_pointer);
      if (!pointer) return message;
      const suffix = { type: "text", text: "\n\n" + pointer };
      if (typeof message.content === "string") {
        if (message.content.includes(pointer)) return message;
        changed = true;
        return { ...message, content: message.content + "\n\n" + pointer };
      }
      if (Array.isArray(message.content)) {
        if (itemsContainPointer(message.content, pointer)) return message;
        changed = true;
        return { ...message, content: [...message.content, suffix] };
      }
      if (Array.isArray(message.parts)) {
        if (itemsContainPointer(message.parts, pointer)) return message;
        changed = true;
        return { ...message, parts: [...message.parts, suffix] };
      }
      return message;
    } catch {
      return message;
    }
  });
  return changed ? next : messages;
}

export default Plugin.define({
  id: "experiencedock-probe",
  setup(ctx) {
    ctx.session.hook("prompt", async (event) => {
      try {
        const sessionID = event && event.sessionID;
        if (!sessionID) return;
        // (i) child/subagent skip — parentID present means subagent.
        const session = await ctx.session.get({ sessionID });
        if (session && session.parentID !== undefined) return;
        // (ii) engine bridge: installed absolute python + hook script paths.
        const config = readPluginConfig();
        if (!config) return;
        const prompt = event && event.prompt;
        if (!prompt || typeof prompt.text !== "string") return;
        // (iii)+(iv) strip pointer blocks before matching, pass via stdin.end,
        // bound the probe, fail-open. On a valid pointer write metadata ONLY:
        // event.prompt.text stays byte-identical (never persisted into chat).
        const stripped = stripPointerBlocks(prompt.text);
        const stdout = await runProbe(
          config,
          stripped,
          resolveCwd(event, session)
        );
        const pointer = normalizePointer(stdout);
        if (!pointer) return;
        const current = event.metadata;
        const base =
          current && typeof current === "object" && !Array.isArray(current)
            ? current
            : {};
        event.metadata = { ...base, experiencedock_pointer: pointer };
      } catch {
        /* fail-open: never block the user's prompt */
      }
    });
    ctx.session.hook("context", async (event) => {
      try {
        if (!event || !Array.isArray(event.messages)) return;
        const next = attachPointerToMessages(event.messages);
        if (next !== event.messages) event.messages = next;
      } catch {
        /* fail-open: never block the model call */
      }
    });
  },
});
