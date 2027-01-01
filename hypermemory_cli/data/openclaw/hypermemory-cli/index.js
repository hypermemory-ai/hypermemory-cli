// HyperMemory for OpenClaw, through the hm CLI (hypermemory-cli).
// Written by `hm setup openclaw`; `hm uninstall openclaw` removes it.
//
// before_prompt_build: runs `hm --json recall` on the current request and injects the
//   results above it (prependContext), plus the HyperMemory protocol in the system
//   prompt (appendSystemContext), on every turn, before the model answers.
// agent_end: after every finished turn, runs `hm --json timeline-write` with a record of
//   the request and the answer, then `hm --json hm_tokens` with the turn's token usage.
//
// Every hm call has a timeout and fails open: a missing hm, a network error or a
// logout never blocks or breaks the agent turn; it is logged through api.logger.

import { execFile } from "node:child_process";
import fs from "node:fs";
import path from "node:path";

const PLUGIN_ID = "hypermemory-cli";
const DEFAULTS = { recallTimeoutMs: 8000, persistTimeoutMs: 10000, recallLimit: 8 };
const RECALL_QUERY_CHARS = 1000;
const RECALL_DESCRIPTION_CHARS = 280;
const SUMMARY_REQUEST_CHARS = 300;
const SUMMARY_ANSWER_CHARS = 500;
const ERROR_CHARS = 300;
const MAX_BUFFER = 4 * 1024 * 1024;
const STATE_MAX_AGE_MS = 30 * 24 * 3600 * 1000;
const RECENT_RUNS_KEPT = 200;
const LIGHTWEIGHT_MAX_CHARS = 80;
const ACKNOWLEDGEMENTS = new Set(["hey", "hello", "hi", "howdy", "thanks", "thank you", "okay", "ok", "got it"]);
const SAFE_ID = /^[A-Za-z0-9_-]{1,160}$/;

export const LIGHTWEIGHT_TURN =
  "HyperMemory turn (lightweight greeting or acknowledgement): no recall and no memory write are needed.";

// ── hm subprocess ────────────────────────────────────────────────────────────

function hmBinary(cfg) {
  const recorded = typeof cfg.hmPath === "string" ? cfg.hmPath.trim() : "";
  if (recorded) {
    try {
      fs.accessSync(recorded, fs.constants.X_OK);
      return recorded;
    } catch {
      // The recorded hm is gone (uninstalled or moved): fall back to hm on PATH.
    }
  }
  return "hm";
}

function errorText(error, stderr) {
  const text = String(stderr || "").trim();
  if (text) {
    try {
      const parsed = JSON.parse(text.split("\n").pop());
      const message = parsed?.error?.message ?? parsed?.message ?? parsed?.detail ?? parsed?.error;
      if (typeof message === "string" && message) return message.slice(0, ERROR_CHARS);
    } catch {
      // not JSON: use the text as is
    }
    return text.slice(0, ERROR_CHARS);
  }
  if (error?.code === "ENOENT") return "hm was not found (hypermemory-cli is not installed or not on PATH)";
  if (error?.killed) return "hm did not answer in time";
  return String(error?.message || error).slice(0, ERROR_CHARS);
}

/** Run `hm --json <args>`; resolves {ok, data, error, exitCode}, never rejects. */
export function runHm(cfg, args, timeoutMs) {
  return new Promise((resolve) => {
    let child;
    try {
      child = execFile(
        hmBinary(cfg),
        ["--json", ...args],
        { timeout: timeoutMs, maxBuffer: MAX_BUFFER, windowsHide: true },
        (error, stdout, stderr) => {
          if (error) {
            const exitCode = typeof error.code === "number" ? error.code : null;
            resolve({ ok: false, error: errorText(error, stderr), exitCode });
            return;
          }
          try {
            resolve({ ok: true, data: stdout.trim() ? JSON.parse(stdout) : null, exitCode: 0 });
          } catch {
            resolve({ ok: false, error: "hm printed output that is not JSON", exitCode: 0 });
          }
        },
      );
    } catch (error) {
      resolve({ ok: false, error: errorText(error, ""), exitCode: null });
      return;
    }
    child.stdin?.end();
  });
}

// ── Message helpers ──────────────────────────────────────────────────────────

export function isLightweight(text) {
  if (typeof text !== "string") return false;
  const words = text.toLowerCase().replace(/[^a-z ]+/g, " ").split(/\s+/).filter(Boolean);
  return text.trim().length <= LIGHTWEIGHT_MAX_CHARS && words.length > 0 && ACKNOWLEDGEMENTS.has(words.join(" "));
}

function textOf(content) {
  if (typeof content === "string") return content;
  if (!Array.isArray(content)) return "";
  return content
    .filter((part) => part && typeof part === "object" && part.type === "text" && typeof part.text === "string")
    .map((part) => part.text)
    .join("\n");
}

function oneLine(text, limit) {
  const flat = String(text || "").replace(/\s+/g, " ").trim();
  return flat.length > limit ? `${flat.slice(0, limit - 1)}…` : flat;
}

/** The messages of the last user turn: its user message and everything after it. */
export function currentTurn(messages) {
  if (!Array.isArray(messages)) return null;
  for (let index = messages.length - 1; index >= 0; index -= 1) {
    const message = messages[index];
    if (message && message.role === "user" && textOf(message.content).trim()) {
      return { user: message, rest: messages.slice(index + 1) };
    }
  }
  return null;
}

function toolCalls(messages) {
  const calls = [];
  for (const message of messages) {
    if (!message || message.role !== "assistant" || !Array.isArray(message.content)) continue;
    for (const part of message.content) {
      if (part && part.type === "toolCall" && typeof part.name === "string") calls.push(part);
    }
  }
  return calls;
}

const HM_COMMAND = /(^|[\s;&|(`'"])hm\s+\S/;
const SHELL_TOOLS = new Set(["exec", "bash", "process", "terminal", "code_execution"]);
const CODING_TOOLS = new Set(["read", "write", "edit", "apply_patch"]);
const RESEARCH_TOOLS = new Set(["web_search", "web_fetch", "x_search", "browser"]);
const DESIGN_TOOLS = new Set(["image_generate", "video_generate", "music_generate"]);
const DOC_TOOLS = new Set(["image", "view_image", "pdf"]);

/** The hm_tokens segment category of one tool call (deterministic, from the tool name and command). */
export function toolCategory(call) {
  const name = String(call.name || "").toLowerCase();
  if (name.startsWith("memory_")) return "memory";
  if (SHELL_TOOLS.has(name)) {
    return HM_COMMAND.test(JSON.stringify(call.arguments ?? "")) ? "memory" : "coding";
  }
  if (CODING_TOOLS.has(name)) return "coding";
  if (RESEARCH_TOOLS.has(name)) return "research";
  if (DESIGN_TOOLS.has(name)) return "design";
  if (DOC_TOOLS.has(name)) return "doc_processing";
  return "automation";
}

/** {category, weight} segments proportional to the turn's tool calls; a turn without tools is chatting. */
export function segmentsFor(calls) {
  if (calls.length === 0) return [{ category: "chatting", weight: 100 }];
  const counts = new Map();
  for (const call of calls) {
    const category = toolCategory(call);
    counts.set(category, (counts.get(category) ?? 0) + 1);
  }
  // Largest-remainder rounding to integer weights that total exactly 100, each at least 1.
  const entries = [...counts.entries()].map(([category, count]) => {
    const exact = (count * 100) / calls.length;
    return { category, weight: Math.max(1, Math.floor(exact)), remainder: exact - Math.floor(exact) };
  });
  let total = entries.reduce((sum, entry) => sum + entry.weight, 0);
  const byRemainder = [...entries].sort((a, b) => b.remainder - a.remainder);
  for (let i = 0; total < 100; i = (i + 1) % byRemainder.length, total += 1) byRemainder[i].weight += 1;
  const byWeight = [...entries].sort((a, b) => b.weight - a.weight);
  for (let i = 0; total > 100; i = (i + 1) % byWeight.length) {
    if (byWeight[i].weight > 1) {
      byWeight[i].weight -= 1;
      total -= 1;
    }
  }
  return entries
    .sort((a, b) => b.weight - a.weight || a.category.localeCompare(b.category))
    .map(({ category, weight }) => ({ category, weight }));
}

/** Summed provider usage of the turn's assistant messages, or null when none reported usage. */
export function turnUsage(messages) {
  const sum = { input: 0, output: 0, cache: 0, total: 0, reported: false };
  for (const message of messages) {
    const usage = message && message.role === "assistant" ? message.usage : null;
    if (!usage || typeof usage !== "object") continue;
    // Text written to the cache is new to the model, so it is input; cache is what was read again.
    const input = (Number(usage.input) || 0) + (Number(usage.cacheWrite) || 0);
    const output = Number(usage.output) || 0;
    const cache = Number(usage.cacheRead) || 0;
    if (input + output + cache === 0) continue;
    sum.reported = true;
    sum.input += input;
    sum.output += output;
    sum.cache += cache;
    sum.total += Number(usage.totalTokens) || input + output + cache;
  }
  return sum.reported ? sum : null;
}

function lastAssistant(messages) {
  for (let index = messages.length - 1; index >= 0; index -= 1) {
    const message = messages[index];
    if (message && message.role === "assistant") return message;
  }
  return null;
}

function answerText(messages) {
  for (let index = messages.length - 1; index >= 0; index -= 1) {
    const message = messages[index];
    if (message && message.role === "assistant") {
      const text = textOf(message.content).trim();
      if (text) return text;
    }
  }
  return "";
}

// ── Per-session turn counter (turn_sequence for hm hm_tokens) ────────────────

function prune(directory) {
  const cutoff = Date.now() - STATE_MAX_AGE_MS;
  for (const name of fs.readdirSync(directory)) {
    const file = path.join(directory, name);
    try {
      if (name.endsWith(".json") && fs.statSync(file).mtimeMs < cutoff) fs.unlinkSync(file);
    } catch {
      // a concurrent prune removed it
    }
  }
}

/** Count this turn in the session's counter file; returns the new turn number or null. */
export function nextTurn(stateDir, sessionId) {
  if (typeof stateDir !== "string" || !stateDir || !SAFE_ID.test(sessionId)) return null;
  const file = path.join(stateDir, `${sessionId}.json`);
  let state = { turns: 0 };
  try {
    const parsed = JSON.parse(fs.readFileSync(file, "utf8"));
    if (parsed && Number.isInteger(parsed.turns)) state = parsed;
  } catch {
    fs.mkdirSync(stateDir, { recursive: true });
    prune(stateDir);
  }
  state.turns += 1;
  const tmp = `${file}.${process.pid}.tmp`;
  fs.writeFileSync(tmp, `${JSON.stringify(state)}\n`);
  fs.renameSync(tmp, file);
  return state.turns;
}

// ── Hooks ────────────────────────────────────────────────────────────────────

function formatRecall(results, limit) {
  return results
    .slice(0, limit)
    .map((item) => {
      const key = item.key || item.entity_id || "?";
      const type = item.node_type || item.node_type_result || "node";
      return `- ${key} [${type}]: ${oneLine(item.description, RECALL_DESCRIPTION_CHARS)}`;
    })
    .join("\n");
}

/** The prompt text the turn's recall runs on: the explicit request when the harness supplies it. */
export function requestText(event) {
  if (typeof event.currentUserMessage === "string") return event.currentUserMessage;
  return typeof event.prompt === "string" ? event.prompt : "";
}

/** The HyperMemory protocol shipped next to this file; empty (and logged) when it cannot be read. */
export function loadProtocol(logger) {
  try {
    return fs.readFileSync(new URL("./protocol.md", import.meta.url), "utf8").trim();
  } catch (error) {
    logger?.warn?.(`${PLUGIN_ID}: protocol.md could not be read: ${error?.message || error}`);
    return "";
  }
}

function withProtocol(protocol, result) {
  return protocol ? { appendSystemContext: protocol, ...result } : result;
}

async function recallText(api, cfg, request, ctx) {
  const args = ["recall", request.slice(0, RECALL_QUERY_CHARS), "--max-results", String(cfg.recallLimit)];
  if (typeof ctx?.sessionId === "string" && ctx.sessionId) args.push("--session-id", ctx.sessionId);
  const result = await runHm(cfg, args, cfg.recallTimeoutMs);
  if (!result.ok) {
    api.logger?.warn?.(`${PLUGIN_ID}: recall failed: ${result.error}`);
    return result.exitCode === 3
      ? `HyperMemory recall: not run (${result.error}). Ask the user to run \`hm login\`.`
      : `HyperMemory recall: failed (${result.error}). Run \`hm --json recall "keywords"\` yourself before answering.`;
  }
  const results = Array.isArray(result.data?.results) ? result.data.results : [];
  if (!results.length) return "HyperMemory recall for this message (run by the plugin): no matching memories.";
  return (
    `HyperMemory recall for this message (run by the ${PLUGIN_ID} plugin, top ${Math.min(results.length, cfg.recallLimit)}; ` +
    `\`hm --json nodes KEY\` gives a full record):\n${formatRecall(results, cfg.recallLimit)}`
  );
}

// A prompt can be rebuilt for one admitted request (retries, compaction); recall it once.
const recallCache = new Map();
const RECALL_CACHE_KEPT = 50;

export async function recallForPrompt(api, cfg, protocol, event, ctx) {
  if (ctx?.trigger === "heartbeat") return undefined;
  const request = requestText(event).trim();
  if (!request) return withProtocol(protocol, {});
  if (isLightweight(request)) return withProtocol(protocol, { prependContext: LIGHTWEIGHT_TURN });
  const cacheKey = typeof event.currentUserMessageId === "string" ? event.currentUserMessageId : "";
  let recall = cacheKey ? recallCache.get(cacheKey) : undefined;
  if (recall === undefined) {
    recall = await recallText(api, cfg, request, ctx);
    if (cacheKey) {
      recallCache.set(cacheKey, recall);
      if (recallCache.size > RECALL_CACHE_KEPT) recallCache.delete(recallCache.keys().next().value);
    }
  }
  return withProtocol(protocol, { prependContext: recall });
}

const recentRuns = [];

function seenRun(runId) {
  if (typeof runId !== "string" || !runId) return false;
  if (recentRuns.includes(runId)) return true;
  recentRuns.push(runId);
  if (recentRuns.length > RECENT_RUNS_KEPT) recentRuns.shift();
  return false;
}

export function buildTurnRecord(event, ctx, turnSequence) {
  const turn = currentTurn(event.messages);
  if (!turn) return null;
  const request = textOf(turn.user.content);
  if (isLightweight(request.trim())) return null;
  const calls = toolCalls(turn.rest);
  const assistant = lastAssistant(turn.rest);
  const usage = turnUsage(turn.rest);
  const tools = [...new Set(calls.map((call) => call.name))];
  const sessionId = ctx.sessionId || ctx.sessionKey || "unknown";
  const provider = ctx.modelProviderId || assistant?.provider || "unknown";
  const model = ctx.modelId || assistant?.model || "unknown";
  const answer = answerText(turn.rest);
  const sequence = turnSequence ?? event.messages.filter((m) => m && m.role === "user").length;

  const summary =
    `OpenClaw turn ${sequence}${ctx.agentId ? ` (agent ${ctx.agentId})` : ""}: ` +
    `asked "${oneLine(request, SUMMARY_REQUEST_CHARS)}"; ` +
    (answer ? `answered "${oneLine(answer, SUMMARY_ANSWER_CHARS)}"` : "no text answer") +
    (tools.length ? `; tools used: ${tools.join(", ")}` : "");
  const meta = {
    source: "openclaw",
    plugin: PLUGIN_ID,
    session_id: sessionId,
    turn_sequence: sequence,
    provider,
    model,
    tool_calls: calls.length,
  };
  if (ctx.agentId) meta.agent_id = ctx.agentId;
  if (ctx.sessionKey) meta.session_key = ctx.sessionKey;
  const runId = event.runId || ctx.runId;
  if (runId) meta.run_id = runId;
  if (Number.isFinite(event.durationMs)) meta.duration_ms = event.durationMs;
  if (tools.length) meta.tools = tools;

  const report = {
    ai_tool: "openclaw",
    provider,
    model,
    session_id: sessionId,
    turn_sequence: sequence,
    segments: segmentsFor(calls),
    timestamp: new Date().toISOString(),
  };
  if (usage) {
    Object.assign(report, {
      measurement_quality: "client_exact",
      input_tokens: usage.input,
      output_tokens: usage.output,
      cache_tokens: usage.cache,
      total_tokens: usage.total,
    });
  } else {
    // The provider reported no usage: estimate from the visible text (about 4 characters a token).
    const visible = request.length + JSON.stringify(turn.rest).length;
    const output = Math.max(1, Math.round(answer.length / 4));
    const input = Math.max(1, Math.round(visible / 4) - output);
    Object.assign(report, {
      measurement_quality: "self_estimated",
      estimation_bias: "high",
      input_tokens: input,
      output_tokens: output,
      total_tokens: input + output,
    });
  }
  return { summary, meta, report };
}

export async function persistTurn(api, cfg, event, ctx) {
  if (!event?.success || !Array.isArray(event.messages) || event.messages.length === 0) return;
  if (ctx?.trigger === "heartbeat") return;
  if (seenRun(event.runId || ctx?.runId)) return;
  const turn = currentTurn(event.messages);
  if (!turn || isLightweight(textOf(turn.user.content).trim())) return;
  let sequence = null;
  try {
    sequence = nextTurn(cfg.stateDir, ctx?.sessionId || ctx?.sessionKey || "");
  } catch (error) {
    api.logger?.warn?.(`${PLUGIN_ID}: could not record the turn counter: ${error?.message || error}`);
  }
  const record = buildTurnRecord(event, ctx ?? {}, sequence);
  if (!record) return;
  const timeline = await runHm(
    cfg,
    ["timeline-write", record.summary, "--meta", JSON.stringify(record.meta)],
    cfg.persistTimeoutMs,
  );
  if (!timeline.ok) api.logger?.warn?.(`${PLUGIN_ID}: timeline-write failed: ${timeline.error}`);
  const tokens = await runHm(cfg, ["hm_tokens", JSON.stringify(record.report)], cfg.persistTimeoutMs);
  if (!tokens.ok) api.logger?.warn?.(`${PLUGIN_ID}: hm_tokens failed: ${tokens.error}`);
  if (timeline.ok && tokens.ok) {
    api.logger?.info?.(`${PLUGIN_ID}: recorded turn ${record.report.turn_sequence} of ${record.report.session_id}`);
  }
}

export function resolveConfig(pluginConfig) {
  const cfg = { ...DEFAULTS };
  for (const [key, value] of Object.entries(pluginConfig ?? {})) {
    if (value !== undefined && value !== null) cfg[key] = value;
  }
  return cfg;
}

export default {
  id: PLUGIN_ID,
  name: "HyperMemory (hm CLI)",
  description: "Recall before every model turn and record every finished turn through the hm CLI.",
  register(api) {
    const cfg = resolveConfig(api.pluginConfig);
    const protocol = loadProtocol(api.logger);
    api.on("before_prompt_build", (event, ctx) => recallForPrompt(api, cfg, protocol, event, ctx), {
      timeoutMs: cfg.recallTimeoutMs + 2000,
    });
    api.on("agent_end", (event, ctx) => persistTurn(api, cfg, event, ctx), {
      timeoutMs: 2 * cfg.persistTimeoutMs + 2000,
    });
  },
};
