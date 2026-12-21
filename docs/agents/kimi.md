# Kimi Code CLI: how `hm setup kimi` forces recall and persistence

Research for `hm setup kimi`, done before any code was written. Every claim below cites
Kimi's official documentation or its source. Source references are to
[MoonshotAI/kimi-code](https://github.com/MoonshotAI/kimi-code) at commit
`5b936697670ed15444bcb4720bd91e6ee776a941` (2026-10-08), whose `apps/kimi-code` is version
2.1.1, the same version as the npm package `@moonshot-ai/kimi-code@2.1.1` used for the real
checks. The bundled `dist/main.mjs` of that npm package was checked against the cited Stop and
prompt-hook source (for example `dist/main.mjs:207130-207150`).

## Which product

"Kimi Code" is **Kimi Code CLI**, Moonshot AI's TypeScript coding agent: repo
`MoonshotAI/kimi-code`, npm package `@moonshot-ai/kimi-code`, command `kimi`
([getting started](https://moonshotai.github.io/kimi-code/en/guides/getting-started.html),
`docs/en/guides/getting-started.md:13-56`). The PyPI packages `kimi-cli` and `kimi-code` are the
archived legacy Python CLI and say so in their PyPI descriptions ("legacy alias of the archived
Python Kimi CLI ... NOT the new Kimi Code CLI"); they are not targeted.

## 1. Hooks: yes, command hooks with blocking events

Docs: [Hooks](https://moonshotai.github.io/kimi-code/en/customization/hooks.html)
(`docs/en/customization/hooks.md`).

- **Where**: `[[hooks]]` tables in `~/.kimi-code/config.toml` (`$KIMI_CODE_HOME/config.toml`),
  fields `event`, `matcher` (regex), `command`, `timeout` (1-600 s, default 30). Extra fields make
  the config fail to load (`hooks.md:40-51`; schema `.strict()` in
  `packages/agent-core-v2/src/features/externalHooks/configSection.ts:10-17`). Enabled Kimi
  plugins can add hooks too (`app/externalHooksRunnerService.ts:126-131`).
- **Events**: 20 names (`internal/types.ts:3-24`, `hooks.md:106-129`). Only `PreToolUse`,
  `Stop` and `UserPromptSubmit` can affect the flow; every other event is observation-only
  (`hooks.md:102-103`).
- **Payload in**: JSON on stdin, keys converted to snake_case (`internal/matchHooks.ts:60-65,
  124-134`): `hook_event_name`, `session_id`, `cwd`, `client_type`, plus per event:
  - `UserPromptSubmit`: `prompt` (a list of content parts `[{"type":"text","text":...}]`, not a
    string) and `is_steer` (`agent/agentExternalHooksService.ts:343-348`). It fires only for
    user-origin prompts (`:338`).
  - `PreToolUse`: `tool_name`, `tool_input`, `tool_call_id`; awaited before the tool and before
    permission checks (`:301-316`, `hooks.md:112`).
  - `PostToolUse` / `PostToolUseFailure`: fire-and-forget (`:318-333`).
  - `Stop`: only `stop_hook_active`, always `false` (`:409-420`). No transcript path and no
    last message.
  - `SessionStart`: `source`, `model`, `profile` (`session/sessionExternalHooksService.ts:109-121`).
  - `SubagentStart` (awaited) / `SubagentStop` (fire-and-forget, success only): `agent_name`
    (`sessionExternalHooksService.ts:155-182`).
- **Output**: exit 0 allows; exit 2 blocks with stderr as the reason; or exit 0 with JSON
  `{"hookSpecificOutput":{"permissionDecision":"deny","permissionDecisionReason":"..."}}` blocks
  (`internal/runHook.ts:140-206`, `hooks.md:80-100`). Hooks fail open on errors and timeouts.
- **Context injection**: yes, on `UserPromptSubmit` only. Plain stdout, or the `message` field of a
  JSON object, is added to the prompt as `<hook_result hook_event="UserPromptSubmit">`
  (`internal/userPrompt.ts:22-73`, `agentExternalHooksService.ts:370-382`). A JSON object without
  `message` injects nothing. `SessionStart` output is ignored.
- **Blocking a stop**: yes, but **once per turn**. A `Stop` block appends the reason as a user
  message and the model continues; `stopHookContinuationUsed` then suppresses every further
  `Stop` hook until the turn ends (`agentExternalHooksService.ts:237-259, 386-388, 411`).
- **Sub-agents share the session**: observed with the real CLI, a sub-agent's turn fires `Stop`
  (and `TurnStarted`) with the main session's `session_id`, between `SubagentStart` and
  `SubagentStop`. A Stop payload does not say which agent is stopping.
- **Fire-and-forget hooks can be killed**: observed with the real CLI, `PostToolUse` hooks that
  took 0.7 s were killed before reading stdin when the turn ended. Only awaited events
  (`UserPromptSubmit`, `PreToolUse`, `Stop`, `SubagentStart`, `SessionStart`) are reliable.

## 2. Other extension points

- **Skills**: `SKILL.md` with required `name` and `description`; user dirs
  `$KIMI_CODE_HOME/skills/` and `~/.agents/skills/`, project dirs `.kimi-code/skills/` and
  `.agents/skills/` at the git root; invoked by `/skill:<name>` or by the model
  ([Agent Skills](https://moonshotai.github.io/kimi-code/en/customization/skills.html),
  `skills.md:59-105`).
- **AGENTS.md**: `$KIMI_CODE_HOME/AGENTS.md` (global), `~/.agents/AGENTS.md`, and per directory
  from the git root to the cwd `.kimi-code/AGENTS.md` plus `AGENTS.md`/`agents.md`, injected into
  the system prompt as reference data (`agents.md:81, 197`;
  `packages/agent-core-v2/src/agent/profile/context.ts:137-184`).
- **SYSTEM.md** replaces the whole main-agent system prompt (`agents.md:156-160`); too invasive to
  install for users.
- **Custom agents**: Markdown files in `$KIMI_CODE_HOME/agents/`, `.kimi-code/agents/`
  (`agents.md:50-78`).
- **Plugins**: can contribute skills, agents, hooks, a `sessionStart.skill`, `systemPrompt` text
  and MCP servers; installed per user only through the TUI `/plugins` manager
  ([Plugins](https://moonshotai.github.io/kimi-code/en/customization/plugins.html),
  `plugins.md:27-59, 283-288, 461-484`). Not used: HyperMemory runs as the CLI or as a plugin, never both.
- **Custom tools**: only through MCP (`mcp.json`); not used, since CLI mode never uses MCP.
- **Slash commands**: built-ins plus skills as `/skill:<name>` (`reference/slash-commands.md`).

## 3. Configuration

- One user-level `config.toml` under `$KIMI_CODE_HOME` (default `~/.kimi-code`); "no project-level
  config file mechanism" ([Config overrides](https://moonshotai.github.io/kimi-code/en/configuration/overrides.html),
  `overrides.md:32`; [Config files](https://moonshotai.github.io/kimi-code/en/configuration/config-files.html),
  `config-files.md:5-13`). Hooks are therefore always user-level.
- Kimi rewrites `config.toml` by line-level edits that keep untouched regions
  (`app/config/tomlWriteback.ts`), so appended `[[hooks]]` tables survive.
- `kimi doctor config [path]` validates a config file and exits 1 on errors
  ([kimi command](https://moonshotai.github.io/kimi-code/en/reference/kimi-command.html),
  `kimi-command.md:209-221`).
- `KIMI_MODEL_*` variables define a temporary model with a custom base URL, which the real check
  uses to point Kimi at a local stub model (`env-vars.md:104-133`).

## 4. The strongest mechanism, and what it cannot enforce

Kimi has command hooks, so `hm setup kimi` reuses the `hm hook <event> --agent kimi` design with a
graft-style `/bin/sh` shim:

| Event | Role |
|---|---|
| `UserPromptSubmit` | Runs a real REST recall on the prompt and injects the results, the per-turn protocol and the full hypermemory-cli skill as `{"message": ...}`. Recall happens every user turn whether or not the model chooses to. |
| `PreToolUse` (matcher `^Bash$`) | Records that this turn ran `hm timeline-write` / `hm hm_tokens`. The shim checks the payload with `case` first, so other Bash calls never start Python. |
| `Stop` | If the substantive turn has not run both commands, blocks once with a reason that tells the model exactly what to run. |
| `SubagentStart` / `SubagentStop` | Track running sub-agents so their `Stop` is not mistaken for the main agent's. |
| `SessionStart` | Records the model alias for the `hm hm_tokens` report. |

The agent persists by itself with `hm` commands (like Codex), not through a writer sub-agent:
a background writer's commands would land after the main `Stop`, and sub-agents share the session.
Instructions also live in `$KIMI_CODE_HOME/AGENTS.md` (marked block) and the skill in
`$KIMI_CODE_HOME/skills/hypermemory-cli/SKILL.md`.

Enforced: recall before the model answers (the hook runs it, not the model), the protocol and
skill in every user turn, and one forced continuation when a substantive turn ends without
`hm timeline-write` and `hm hm_tokens`.

Not enforceable in Kimi 2.1.1:

- **More than one Stop reminder per turn.** If the model ignores the single continuation, the
  turn ends unpersisted (`agentExternalHooksService.ts:411`).
- **Whether the commands succeeded.** Success is only reported by fire-and-forget `PostToolUse`,
  which can be killed at turn end, so the check uses `PreToolUse` (the command was issued; a
  failing `hm` call still counts, and so does a call the user then declines to approve).
- **The quality of what is stored.** Only that the turn wrote its timeline entry and token
  report.
- **A main-agent Stop while a background sub-agent is still running**, or after a sub-agent
  failed without `SubagentStop`, is allowed, because the Stop payload cannot say which agent is
  stopping. Open sub-agent records expire after 2 hours, Kimi's default sub-agent timeout
  (`reference/tools.md:99`).
- **Persistence by sub-agents** counts for the main turn, for the same reason.
- **Session-start context**: `SessionStart` cannot inject; the first recall happens on the first
  user prompt.
- **Project-only hooks**: Kimi has no project config, so `--scope project` registers its hooks in
  the user `config.toml`; the project shim exits without output outside that repository, and the
  user-scope hooks stand aside inside a repository that has a project install.

## Verified against the real CLI

`@moonshot-ai/kimi-code@2.1.1` installed into a scratch npm prefix, run with a temporary `HOME`
and `KIMI_CODE_HOME`, and pointed through `KIMI_MODEL_*` at a local scripted OpenAI-compatible
stub model. Real HyperMemory credentials were copied into the temporary hm config.

- `kimi doctor config` accepts the `config.toml` that `hm setup kimi` writes; `hm doctor` passes
  every Kimi check, including its own run of `kimi doctor config` and the hook self-test.
- The model request carried the `AGENTS.md` block (`<!-- From: $KIMI_CODE_HOME/AGENTS.md -->`), the
  skill in Kimi's skill listing ("- hypermemory-cli: Persistent memory graph ..."), and the prompt
  with the injected `<hook_result hook_event="UserPromptSubmit">` holding live recall results.
- A turn answered without persisting got exactly one continuation message starting with
  "BLOCKED by the HyperMemory Stop hook"; a turn that ran `hm timeline-write` and `hm hm_tokens`
  ended without one; an `explore` sub-agent's Stop was not blocked while the main agent's was; a
  "thanks" turn skipped recall and the Stop check.
- With `--scope project`, hooks acted inside the repository and printed nothing in a directory
  outside it.
