# OpenClaw: how HyperMemory runs on every turn

Research behind `hm setup openclaw` (hypermemory-cli). It was checked against OpenClaw
**2026.9.9** (npm `openclaw`, GitHub `openclaw/openclaw`, tag `v2026.9.9`). The npm package ships
its docs under `docs/`. Each doc path below maps to `https://docs.openclaw.ai/<path>` without
the `.md`. Source references are `file:line` at tag `v2026.9.9`, or in the installed npm
`dist/` where noted.

## 1. Hook systems, and which ones run on every turn

OpenClaw has three separate hook systems (`plugins/hooks.md:16-28`,
https://docs.openclaw.ai/plugins/hooks):

| System | Registration | Can change the model turn? |
|---|---|---|
| **Typed plugin hooks** | `api.on("<name>", handler, opts)` inside a native plugin's `register(api)` | Yes. This is the only surface that can add prompt context or act on the finished turn. |
| **Internal hooks** | `HOOK.md` plus a handler in a hook directory, or `api.registerHook(...)`, using colon event names | No. They react to coarse events only (`automation/hooks/event-types.md:22-36`): `command:new/reset/stop`, `session:compact:*`, `session:patch`, `agent:bootstrap` (workspace bootstrap files, once per session), `gateway:*`, `message:received/transcribed/preprocessed/sent`. |
| **Webhooks** | Gateway HTTP endpoints | No. They only trigger agent runs from outside. |

`api.registerHook` with a typed name such as `before_tool_call` produces only a warning. The
typed runner never calls it (`plugins/hooks.md:24-28`).

The typed hook catalog is in `plugins/hooks/reference.md:118-218`
(https://docs.openclaw.ai/plugins/hooks/reference). The source of truth is
`PLUGIN_HOOK_NAMES` in `src/plugins/hook-types.ts:107-148`. These are the agent-turn hooks
that run on **every model turn**:

| Hook | Kind | Every turn? | Use for HyperMemory |
|---|---|---|---|
| `before_model_resolve` | modify | yes | model/provider override only |
| `agent_turn_prepare` | modify | yes (embedded/CLI only) | `prependContext`/`appendContext`. Not wired into Codex/Copilot (`prompt-and-session.md:68-72`). |
| **`before_prompt_build`** | modify | **yes, before the model is called** | returns `prependContext`, `appendContext`, `systemPrompt`, `prependSystemContext`, `appendSystemContext`, `toolsAllow` (`src/plugins/hook-before-agent-start.types.ts:21-51`). The documented "add context for a turn" hook (`plugins/hooks.md:159-168`). Supported on embedded, CLI, Codex and Copilot runtimes. |
| `before_agent_run` | gate | yes (embedded/CLI) | blocks a run. Not useful for injection. |
| `before_agent_reply` | claim | yes | replaces the model with a synthetic reply |
| `before_agent_finalize` | modify | when a natural final answer is about to be accepted | can ask for **one more model pass** (`action: "revise"`). Not run on abort. Copilot does not dispatch it (`prompt-and-session.md:271-301`). |
| **`agent_end`** | observe | **yes, after every run** | receives `{runId, messages, success, error, durationMs}` (`src/plugins/hook-types.ts:403-409`). The documented "flush state after a turn" hook (`plugins/hooks.md:168`). Local one-shot paths await it before process exit (`prompt-and-session.md:245-252`). |
| `llm_input` / `llm_output` | observe | every provider call | raw input/output plus usage |

`before_agent_start`, which older third-party memory plugins used, is **not** in the 2026.9.9 hook
list (`src/plugins/hook-types.ts:107-148`). `before_prompt_build` and `agent_end` replace it.

**Permission gates** (`plugins/hooks.md:118-136`, `src/plugins/hook-policy-decisions.ts:6-17`,
`src/plugins/hook-types.ts:178-201`):

- A non-bundled plugin needs `plugins.entries.<id>.hooks.allowConversationAccess: true` before
  it may register `before_model_resolve`, `agent_turn_prepare`, `before_prompt_build`,
  `before_agent_reply`, `llm_input`, `llm_output`, `before_agent_finalize`, `agent_end` or
  `before_agent_run`. Bundled plugins have this access by default. Without the flag the hooks
  are silently blocked.
- `hooks.allowPromptInjection: false` blocks `agent_turn_prepare`, `before_prompt_build` and
  next-turn injections. It is allowed by default.

**Budgets** (`plugins/hooks/reference.md:89-100`): `before_prompt_build` gets 15 s per handler,
then the failure is logged and skipped. `agent_end` gets 30 s, then OpenClaw logs and continues.
A plugin can set `timeoutMs` per registration, and operators can override it with
`plugins.entries.<id>.hooks.timeouts.<hook>` (`reference.md:53-76`).

## 2. Installing and enabling a plugin

- Config file: `~/.openclaw/openclaw.json` (JSON5). The environment overrides it with
  `OPENCLAW_CONFIG_PATH`, `OPENCLAW_STATE_DIR` and `OPENCLAW_HOME`
  (`help/environment.md:36-46, 308-315`). OpenClaw's own writer (`openclaw config set`) writes
  strict JSON with a two-space indent. I confirmed this against 2026.9.9.
- A native plugin is a directory with `openclaw.plugin.json` (`id`, `configSchema`, and
  `activation.onStartup`, which every plugin should set) and a `package.json` whose
  `openclaw.extensions` names the entry module (`plugins/hooks.md:38-77`,
  `plugins/manifest.md`, `plugins/manifest/capabilities.md:213-246`). A hook-only plugin
  declares `activation.onCapabilities: ["hook"]` (`tools/plugin.md:280-292`). The entry module
  default-exports `{id, name, description, register(api)}`. `definePluginEntry` returns exactly
  that object (`dist/plugin-entry-*.mjs:13-28`). A plain ESM `index.js` loads without importing
  the SDK, which I verified.
- Discovery (`gateway/config-extensions.md:205-206`, `plugins/manifest/package-json.md:127-141`):
  - explicit `plugins.load.paths` (origin `config`)
  - `<workspace>/.openclaw/extensions` (origin `workspace`, **disabled by default**,
    `tools/plugin.md:209`)
  - `~/.openclaw/extensions` (global)
  - bundled plugins
- Enablement and policy keys (`tools/plugin.md:180-215`):
  - `plugins.enabled`: a master switch.
  - `plugins.allow`: an **exclusive** allowlist. Setting it blocks every unlisted plugin.
  - `plugins.deny`: wins over everything else.
  - `plugins.entries.<id>.enabled`.
  - `plugins.entries.<id>.config`: becomes `api.pluginConfig`.
  - `plugins.entries.<id>.hooks`.
- CLI (`plugins/manage-plugins.md`, `cli/plugins*.md`):
  - `openclaw plugins install --link <dir>`, `enable`, `disable`, `uninstall` and `reload`.
  - `openclaw plugins list --json`: a cold inventory.
  - `openclaw plugins inspect <id> --runtime --json`: loads the plugin and lists its
    `typedHooks` and its `policy`.
  - `install --link` creates a managed install record and needs capability consent, which
    means `--accept-capabilities` when the command is non-interactive. A bare
    `plugins.load.paths` entry is the documented way to select a local plugin directory
    (`manage-plugins.md:211-218, 448-450`).
- Config edits apply to a running Gateway in the default hybrid reload mode
  (`manage-plugins.md:281-287`). Without a running Gateway they apply on the next start.
- `openclaw hooks list|info|enable|disable` manages **internal** hooks only. Plugin-registered
  internal hooks appear as `plugin:<id>` and follow the plugin's enablement
  (`automation/hooks.md:115-127`).
- Workspace vs global: `openclaw.json` is global. The **workspace** is the agent's home
  directory: `~/.openclaw/workspace`, `agents.defaults.workspace`, `OPENCLAW_WORKSPACE_DIR`, or
  `--cwd` for `openclaw agent exec` (`concepts/agent-workspace.md:21-45`, `cli/agent.md:38`).

## 3. Skills (SKILL.md)

A skill is a directory containing `SKILL.md` with YAML front matter (`name`, `description`).
The model sees each skill's name and description and reads the body on demand.

Load order, highest precedence first (`tools/skills.md:37-48`,
https://docs.openclaw.ai/tools/skills):

1. `<workspace>/skills`
2. `<workspace>/.agents/skills`
3. `~/.agents/skills` (default state only)
4. **`<state-dir>/skills`** (managed: shared by every agent)
5. workshop skills
6. bundled skills
7. `skills.load.extraDirs` and plugin skills

Grouped layouts are found up to 6 levels deep. `openclaw skills list --json` reports each
skill's `source`, `eligible` and `modelVisible`. Workspace instruction files (`AGENTS.md`,
`SOUL.md`, `USER.md` and others) are injected at session start. `openclaw setup` seeds them
only when they are missing (`concepts/agent-workspace.md:47-55, 67-110`).

## 4. How the existing memory plugins do it

- **memory-lancedb** (official external plugin; `extensions/memory-lancedb/`; docs
  `plugins/memory-lancedb.md:11-14, 217-224`):
  - Recall: `api.on("before_prompt_build", createAutoRecallHook(...), { requiresToolAuthority: true })`
    (`index.ts:513-525`). The hook embeds the current prompt, searches, and returns
    `{ prependContext }` (`auto-recall.ts:40-123`).
  - Capture: `api.on("agent_end", ...)` (`index.ts:527-624`) reads `event.messages`, skips
    unsuccessful, empty and incognito runs, and stores matching user text.
  - It also claims the memory slot with `api.registerMemoryCapability` (`index.ts:218`).
- **active-memory** (bundled): `api.on("before_prompt_build", ...)` runs a bounded recall and
  injects it (`dist/extensions/active-memory/index.js:114-351`). `agent_end` cleans up its run
  state (`index.js:352-356`).
- **memory-core** (bundled): `before_prompt_build` returns `{ prependContext }` with matched
  standing intents (`dist/extensions/memory-core/index.js:954-984`).

## 5. Can a plugin inject before the model answers and persist after every turn without a model tool call?

**Yes.** `before_prompt_build` runs on every turn before the model is called, and its
`prependContext` and `appendSystemContext` reach the provider request. `agent_end` runs after
every run with the full message list and provider usage, so the plugin itself can persist the
turn. No model cooperation is needed for either step. Both hooks need
`hooks.allowConversationAccess: true` for a non-bundled plugin.

I verified all of this end to end with OpenClaw 2026.9.9 in a temporary HOME, using
`openclaw agent --local` against a local OpenAI-compatible stub provider:

- the recall text appeared in the user message sent to the model;
- the protocol appeared in the system prompt under "OpenClaw plugin-injected system context";
- `agent_end` received `messages` whose assistant entries carry
  `usage {input, output, cacheRead, cacheWrite, totalTokens}`.

## 6. What `hm setup openclaw` installs (strongest documented mechanism)

A native plugin, `hypermemory-cli` (`hypermemory_cli/data/openclaw/hypermemory-cli/`), that
talks to HyperMemory only by running `hm --json ...`. It uses the absolute hm path recorded at
setup (`config.hmPath`) and falls back to `hm` on PATH. Every call has a timeout and fails open.

- `before_prompt_build`:
  - runs `hm --json recall "<current request>" --max-results 8 --session-id <session>`;
  - injects the results as `prependContext`;
  - adds `protocol.md` as `appendSystemContext`;
  - skips heartbeat turns and lightweight greetings;
  - caches per `currentUserMessageId`, so prompt rebuilds recall once.
- `agent_end` runs after every successful, non-lightweight turn:
  - `hm --json timeline-write "<request and answer>" --meta {...}`;
  - `hm --json hm_tokens '<report>'`. The report holds exact provider usage
    (`measurement_quality: client_exact`). It is estimated and marked `self_estimated` only
    when the provider reports no usage. `segments` is an array of `{category, weight}`
    derived from the turn's tool calls, totalling 100. A turn with no tool calls is
    `chatting`.
  - `turn_sequence` comes from a per-session counter in `~/.config/hypermemory/hook-state/openclaw`.
- The model persists durable facts itself with `hm store`/`update`/`relate`/`forget`, as the
  protocol instructs. It does not run `timeline-write` or `hm_tokens`, because the plugin does
  that.

Writes, all recorded in `~/.config/hypermemory/setup-manifest.json` and reversed exactly by
`hm uninstall openclaw`:

| Scope | Plugin files | openclaw.json | Skill | Instruction block |
|---|---|---|---|---|
| user | `~/.config/hypermemory/openclaw/hypermemory-cli/` | `plugins.entries.hypermemory-cli` (`enabled`, `hooks.allowConversationAccess`, `config.hmPath`, `config.stateDir`); `plugins.load.paths` item; `plugins.allow` item only if that allowlist already exists | `<state-dir>/skills/hypermemory-cli/SKILL.md` | marked block in the workspace `AGENTS.md`, if OpenClaw has seeded it |
| project | `<repo>/.openclaw/extensions/hypermemory-cli/` (workspace plugin root) | the same `plugins.entries` keys (no load path) | `<repo>/skills/hypermemory-cli/SKILL.md` | none: `<repo>/AGENTS.md` belongs to `hm setup codex --scope project`, and the plugin injects the protocol anyway |

`hm doctor` checks the following:

- the plugin files are unchanged;
- the `openclaw.json` policy (enabled, conversation access, allow/deny, load path);
- that hm resolves;
- a self-test that loads the installed plugin through its `register(api)` with node and runs
  `before_prompt_build`, which performs a real `hm recall`;
- `openclaw plugins inspect hypermemory-cli --runtime --json`, which must show both typed
  hooks and conversation access.

## Caveats

- hm setup edits strict JSON only. If `openclaw.json` uses JSON5-only syntax (comments,
  trailing commas), setup stops and explains how to fix it.
- A `plugins.load.paths` plugin has no install record, so OpenClaw logs that it "can't verify
  where this plugin came from". The plugin still loads (status `loaded`). Publishing the plugin
  to ClawHub or npm would remove the warning.
- The plugin records turns that end successfully. Aborted or failed runs are not written to
  the timeline.
