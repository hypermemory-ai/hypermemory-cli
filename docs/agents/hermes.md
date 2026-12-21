# Hermes Agent: how an integration runs on every turn

Research for `hm setup hermes`, done before any code was written. Sources are the
official Hermes Agent docs and the installed Hermes source (hermes-agent 0.17.0,
commit `d6cf383`, at `~/.hermes/hermes-agent`; the `hermes` launcher at
`~/.local/bin/hermes` execs `~/.hermes/hermes-agent/venv/bin/hermes`). Line numbers
refer to that tree.

Docs:

- Memory provider plugins (developer guide):
  https://hermes-agent.nousresearch.com/docs/developer-guide/memory-provider-plugin
- Memory providers (user guide):
  https://hermes-agent.nousresearch.com/docs/user-guide/features/memory-providers
- Event hooks: https://hermes-agent.nousresearch.com/docs/user-guide/features/hooks
- Plugins: https://hermes-agent.nousresearch.com/docs/user-guide/features/plugins
- Skills: https://hermes-agent.nousresearch.com/docs/user-guide/features/skills

## 1. Memory-provider lifecycle: what runs, and when

A memory provider subclasses `agent.memory_provider.MemoryProvider`
(`agent/memory_provider.py:43`). `MemoryManager` (`agent/memory_manager.py:353`) holds
the built-in provider plus at most one external provider and fans every call out to it.

| Method | When Hermes calls it | Source |
|---|---|---|
| `is_available()` | Agent init, before activation; must not use the network | `agent/agent_init.py:1175`, `agent/memory_provider.py:53-59` |
| `initialize(session_id, **kw)` | Once per agent, with `hermes_home`, `platform`, `agent_context="primary"`, profile and gateway identity | `agent/agent_init.py:1177-1222`, `agent/memory_manager.py:1064-1081` |
| `system_prompt_block()` | System prompt assembly, once per session (the prompt is cached on the agent) | `agent/system_prompt.py:437-444`, `:470-473` |
| `on_turn_start(turn, message)` | Every user turn, before prefetch (0.17.0 passes no kwargs) | `agent/turn_context.py:446-451` |
| `prefetch(query)` | Every user turn, once, synchronously, before the tool loop; the result is fenced in `<memory-context>` and appended to the current user message at API-call time (never persisted) | `agent/turn_context.py:453-460`, `agent/conversation_loop.py:746-757`, `agent/memory_manager.py:336-350`, `:495-515` |
| `sync_turn(user, assistant, session_id=, messages=)` | After every completed turn, on the manager's single background worker (writes are serialized, turn N lands before N+1) | `agent/turn_finalizer.py:440-446`, `run_agent.py:3088-3141`, `agent/memory_manager.py:558-645` |
| `queue_prefetch(query)` | After every completed turn, same worker, keyed on the turn just finished | `run_agent.py:3137-3140`, `agent/memory_manager.py:517-545` |
| `get_tool_schemas()` / `handle_tool_call()` | Tools are added to the model's tool list when the `memory` toolset is enabled; reserved core tool names are rejected | `agent/memory_manager.py:82-160`, `:374-440`, `agent/tool_executor.py:1257` |
| `on_memory_write(action, target, content)` | When the built-in `memory` tool writes | `agent/memory_manager.py:874-983` |
| `on_pre_compress(messages)` | Before context compression | `agent/conversation_compression.py:449` |
| `on_session_end(messages)` | Real session boundaries only: CLI exit, `/new`/`/reset`, gateway expiry, compression rotation; not per turn | `run_agent.py:3031-3066`, `cli.py:1041`, `cli.py:6598`, `gateway/run.py:4962` |
| `shutdown()` | After `on_session_end`, once the background worker drained for at most 5 s | `agent/memory_manager.py:999-1056` |

`sync_turn` is skipped when the turn was interrupted, when the final response is
empty, or when the user message is a bare `/skill` invocation with no instruction
(`run_agent.py:3117-3127`, `agent/memory_manager.py:478-493`). Subagents and the
background review fork are built with `skip_memory=True` and get no provider
(`tools/delegate_tool.py:1248`, `agent/background_review.py:654`).

The docs' "How It Works" list matches this: inject provider context into the system
prompt, prefetch before each turn, sync after each response, extract on session end,
mirror built-in memory writes, add provider tools. The current online developer guide
says `sync_turn()` MUST be non-blocking and mentions `spawn_context_thread` and a
`hermes_agent.memory_providers` entry point; neither exists in the installed 0.17.0
(`grep` finds no match), so the plugin must not depend on them.

## 2. Separate hook and event systems

Hermes has three hook systems besides memory providers (hooks doc, top table):

1. **Gateway hooks**: `HOOK.yaml` + `handler.py` in `~/.hermes/hooks/`, gateway only.
2. **Plugin hooks**: `ctx.register_hook(name, cb)` from a *general* plugin; names in
   `VALID_HOOKS` (`hermes_cli/plugins.py:129-196`). `pre_llm_call` is the only one whose
   return value injects context (into the user message); `post_llm_call`,
   `on_session_end`, etc. are observers.
3. **Shell hooks**: a `hooks:` block in config.yaml running scripts with JSON on stdin,
   gated by a first-use consent allow-list (`agent/shell_hooks.py:1-60`).

A memory provider cannot use the plugin-hook system: the general `PluginManager`
classifies a user plugin whose `__init__.py` mentions `MemoryProvider` as
`kind: exclusive` and does not load it (`hermes_cli/plugins.py:1287-1300`,
`:1473-1491`), and the memory loader's context object ignores `register_hook`
(`plugins/memory/__init__.py:319-336`). General plugins in `~/.hermes/plugins/` are
also opt-in through `plugins.enabled` (`hermes_cli/plugins.py:1330-1346`). The memory
provider lifecycle above is therefore the supported per-turn mechanism for a memory
backend, and it needs no consent step.

## 3. Discovery and enabling

- Discovery (`plugins/memory/__init__.py`): bundled `plugins/memory/<name>/` first, then
  user `$HERMES_HOME/plugins/<name>/` (`:64-71`, `:90-121`); bundled wins on a name
  clash (`:115`). A user directory counts as a provider when its `__init__.py`
  contains `MemoryProvider` or `register_memory_provider` in the first 8 KiB
  (`:74-87`). The module loads as `_hermes_user_memory.<name>`; every sibling `*.py`
  is executed first as a submodule (`:269-286`), then `register(ctx)` is called and
  must call `ctx.register_memory_provider(provider)` (`:295-303`).
- `plugin.yaml` supplies the description shown by `hermes memory setup/status`
  (`:155-165`) and `pip_dependencies` that `hermes memory setup` installs
  (`hermes_cli/memory_setup.py:80-174`). `kind: exclusive` is a valid kind
  (`hermes_cli/plugins.py:257`).
- Activation is the `memory.provider` config key (default `""` = built-in only,
  `hermes_cli/config.py:1977-1981`), read in `agent/agent_init.py:1166-1176`. The docs
  give three ways: `hermes memory setup` (interactive picker), `hermes plugins` →
  Provider Plugins, or setting `memory.provider` in config.yaml.
  `hermes memory setup <name>` calls the provider's `post_setup()` when it has one
  (`hermes_cli/memory_setup.py:216-251`). The non-interactive CLI form is
  `hermes config set memory.provider <name>` (`hermes_cli/config.py:6860-6957`,
  `:6974-6986`), which rewrites config.yaml from the raw user config.
- `hermes memory status` prints the active provider, whether its plugin is installed
  and whether `is_available()` is true (`hermes_cli/memory_setup.py:434-503`).
- A provider may ship `cli.py` with `register_cli(subparser)` and a
  `<name>_command(args)` handler; it becomes `hermes <name> ...` only while that
  provider is active (`plugins/memory/__init__.py:354-450`, `hermes_cli/main.py:12389-12404`).
  When the provider is not active, an unknown first word is routed as a chat prompt
  (`hermes_cli/main.py:11625-11643`), so callers must check activation first.
- The user-guide plugins page says user memory providers go in
  `~/.hermes/plugins/memory/<name>/`; the 0.17.0 loader does not scan that path, it
  scans `$HERMES_HOME/plugins/<name>/`.
- Skills: any `SKILL.md` under `$HERMES_HOME/skills/` (any depth) with `name` and
  `description` front matter is listed to the model (`agent/skill_utils.py:499-506`,
  `:696-716`; skills doc "SKILL.md Format").

## 4. Which Python interpreter loads plugins

Plugins are imported in-process by the interpreter running Hermes: for this install
`~/.hermes/hermes-agent/venv/bin/python` (CPython 3.11.15). The launcher unsets
`PYTHONPATH`/`PYTHONHOME`. That venv has `httpx` and `PyYAML` but not
`hypermemory_cli`, so the plugin must be stdlib-only and reach HyperMemory by running
the `hm` executable as a subprocess. The `hm` subprocess inherits the user's
environment (`HOME`, `HYPERMEMORY_API_KEY`), so `hm login` credentials apply.

## 5. Can a provider force persistence without a model tool call?

Yes. `sync_turn` is called by Hermes itself after every completed turn whether or not
the model called a tool (`agent/turn_finalizer.py:440`), and `on_session_end` at every
session boundary; recall via `prefetch` is likewise unconditional and lands in the
user message before the model answers. Limits: interrupted turns and empty responses
are not synced; the final background sync gets at most 5 s at shutdown. Hermes does not
pass token usage or (in 0.17.0) the model to the provider, but it adds every API call's
provider-reported usage to the session row in `$HERMES_HOME/state.db` as the call returns
(`agent/conversation_loop.py:1886-1910`, `hermes_state.py:1588-1660`; `SessionDB(read_only=True)`
attaches without locks, `hermes_state.py:700-717`). The difference of those counters
between `on_turn_start` and `sync_turn` is the turn's exact usage, including the model
and billing provider.

## Design consequences for `hm setup hermes`

- Install a memory-provider plugin at `$HERMES_HOME/plugins/hypermemory/`
  (`plugin.yaml`, stdlib-only `__init__.py`, `cli.py`, and `settings.json` holding the
  absolute `hm` path and timeouts) and activate it with
  `hermes config set memory.provider hypermemory`, recording the previous value.
  `hermes config set` rewrites config.yaml from the parsed user config (YAML comments are
  not kept, as with `hermes memory setup`); uninstall sets the previous value back the same
  way, which leaves `provider: ''` (Hermes's default) where the key was absent.
- `prefetch` runs `hm --json recall` on the real prompt (bounded timeout, cached per
  query) and returns the results; `system_prompt_block` states the protocol.
- `sync_turn` queues `hm --json timeline-write` and `hm --json hm_tokens` (exact usage from
  the state.db counters, a text-length estimate only when they cannot be read) for the turn
  on the provider's own worker thread (non-blocking for any Hermes version);
  `on_memory_write` mirrors built-in memory writes with `hm --json store`;
  `on_session_end`/`shutdown` flush the queue with a bounded wait. Every call fails
  open.
- Tools `hypermemory_recall/store/update/relate/find/nodes/timeline_write` wrap the
  matching `hm` commands.
- Install the hypermemory-cli skill at `$HERMES_HOME/skills/hypermemory-cli/SKILL.md`.
- `hm doctor` verifies files, activation (config + `hermes memory status`), the `hm`
  path, and runs `hermes hypermemory selftest`, which loads the provider inside the
  real Hermes interpreter and performs a live read-only recall.
