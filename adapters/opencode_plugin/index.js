// topicdock:plugin-managed
// TopicDock OpenCode V2 thin plugin (design M8/C3; OQ1 closed on local v2.4.4).
//
// Fail-open by contract (P4): any TopicDock error must never block the user's
// prompt. Only `ctx.session.hook("prompt")` is registered. Child/subagent
// sessions (`session.parentID` present, probe (b)) are skipped. The engine
// probe runs argv-only via execFile with a 500ms timeout; the hook AWAITS the
// bounded probe promise and mutates `event.prompt.text` BEFORE returning —
// the host awaits the hook and persists the prompt when it resolves (probe
// (c)), so a fire-and-forget mutation would land after persistence and be
// lost. Empty stdout leaves the prompt untouched (QS2).
import { execFile } from "node:child_process";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { Plugin } from "@opencode/plugin";

const POINTER_LIMIT = 600;
const PROBE_TIMEOUT_MS = 500;

/** Host-import-free pure helper (QS2): append the probe pointer to a prompt.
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

/** Bounded engine probe: resolves within 500ms + epsilon ALWAYS — with the
 * pointer stdout on success, or "" on error/timeout (fail-open, no append). */
function runProbe(config, sessionID) {
  return new Promise((resolve) => {
    try {
      execFile(
        config.pythonBin,
        [
          config.hookScript,
          "probe",
          "--session-id", sessionID,
          "--client", "opencode",
          "--format", "pointer",
        ],
        { timeout: PROBE_TIMEOUT_MS },
        (error, stdout) => resolve(error ? "" : String(stdout || "")),
      );
    } catch {
      resolve(""); // fail-open: never block the user's prompt
    }
  });
}

export default Plugin.define({
  id: "topicdock-sync",
  setup(ctx) {
    ctx.session.hook("prompt", async (event) => {
      try {
        const sessionID = event && event.sessionID;
        if (!sessionID) return;
        // (i) child/subagent skip — parentID present means subagent (probe (b)).
        const session = await ctx.session.get({ sessionID });
        if (session && session.parentID !== undefined) return;
        // (ii) engine bridge: installed absolute python + hook script paths;
        // missing/unreadable plugin-config.json fails open with NO append.
        const config = readPluginConfig();
        if (!config) return;
        const prompt = event && event.prompt;
        if (!prompt) return;
        // (iii)+(iv) argv-only, 500ms bounded, fail-open; the awaited promise
        // gates prompt admission, so the append lands before persistence.
        const stdout = await runProbe(config, sessionID);
        const appended = appendPointer(prompt.text, stdout);
        if (appended !== prompt.text) prompt.text = appended;
      } catch {
        /* fail-open: never block the user's prompt */
      }
    });
  },
});
