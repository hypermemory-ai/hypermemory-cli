"""Text that setup installs and the hooks inject. Every command named here exists in the hm CLI."""

from __future__ import annotations

import json
import os
import shlex
import sys
from pathlib import Path

from .paths import WRITER_AGENT_NAME

# ── Hook registrations ───────────────────────────────────────────────────────

HOOK_EVENTS = {
    # SubagentStop checks that the memory writer saved the turn; only Claude Code has that agent.
    # PreToolUse refuses the tools of a HyperMemory connector on the Claude account (CONNECTOR_TOOLS).
    "claude": ("SessionStart", "UserPromptSubmit", "Stop", "SubagentStop", "PreToolUse"),
    "codex": ("SessionStart", "UserPromptSubmit", "Stop"),
}
EVENT_ARG = {
    "SessionStart": "session-start",
    "UserPromptSubmit": "user-prompt-submit",
    "Stop": "stop",
    "SubagentStop": "subagent-stop",
    "PreToolUse": "pre-tool-use",
}
# Both agents read hook timeouts in seconds. The prompt hook's recall, including one
# OAuth refresh and one retry, is bounded below its timeout (see hooks.RECALL_TIMEOUT).
HOOK_TIMEOUT = {"SessionStart": 15, "UserPromptSubmit": 15, "Stop": 10, "SubagentStop": 10, "PreToolUse": 10}
CODEX_CONTEXT_LIMIT = 16000
# Claude Code shows the model at most 10,000 characters of a hook's context. It replaces a longer
# one with a 2,000-character preview, so nothing after that would be read. The rest is headroom.
CLAUDE_CONTEXT_LIMIT = 9800

# Every tool of HyperMemory's MCP server. A connector on the person's Claude account also reaches Claude on
# this computer, where hm does that work: with both, a message is searched and saved twice. The terminal and
# IDEs leave the connector out because of `deniedMcpServers` in the user settings. The desktop app does not
# read that list for connectors, so there the PreToolUse hook refuses these tools. They are listed in full:
# another server may have tools that start with hm_ as well.
CONNECTOR_TOOLS = (
    "hm_add_relationships",
    "hm_find_related",
    "hm_forget",
    "hm_get_chat_context",
    "hm_get_nodes",
    "hm_get_overview",
    "hm_ingest",
    "hm_list_files",
    "hm_list_orphans",
    "hm_recall",
    "hm_skill",
    "hm_store",
    "hm_tabular",
    "hm_timeline",
    "hm_timeline_write",
    "hm_tokens",
    "hm_update",
    "hm_upload_file",
)
# The server name is free: a connector is called what the person called it, or by an id in the desktop app.
CONNECTOR_TOOL_PATTERN = f"^mcp__.+__({'|'.join(CONNECTOR_TOOLS)})$"

# The commands Claude Code may run without asking: the memory commands of the writer and the main
# agent. Without them each save waits for a permission prompt, or is denied where nobody can
# answer one. Login, configuration, setup, export and admin commands still ask.
_READ_COMMANDS = ("recall", "overview", "nodes", "find", "relationships", "timeline")
_WRITE_COMMANDS = ("store", "update", "relate", "forget", "timeline-write")
# Choosing the project's organization happens after the person named it, so it needs no second yes.
_ORG_COMMANDS = ("list", "show", "use")
# The Friday job of the Weekly Summary runs while nobody is there. What it sends goes only to the person's own
# address, and only after they turned it on.
_WEEKLY_COMMANDS = ("start", "entries", "check", "send", "off")
_MEMORY_COMMANDS = (*_READ_COMMANDS, *_WRITE_COMMANDS, *(f"org {command}" for command in _ORG_COMMANDS))
_CLAUDE_COMMANDS = (*_MEMORY_COMMANDS, *(f"weekly-summary {command}" for command in _WEEKLY_COMMANDS))
# The skill writes `hm --json COMMAND`, the instructions `hm COMMAND`; a rule matches the command as it is written.
CLAUDE_ALLOW = tuple(f"Bash({hm} {command} *)" for hm in ("hm", "hm --json") for command in _CLAUDE_COMMANDS)


def codex_rules() -> str:
    """The same for Codex, as a rules file (https://learn.chatgpt.com/docs/agent-configuration/rules).

    Codex runs commands without network access by default, and every hm command needs it: without these
    rules Codex asks before each one, or fails where nobody can answer. Codex reports its own tokens.
    """
    commands = json.dumps([*_READ_COMMANDS, *_WRITE_COMMANDS, "hm_tokens"])
    organizations = json.dumps(list(_ORG_COMMANDS))
    reason = 'justification = "HyperMemory searches and saves your memory with this command"'
    rules = [
        f'prefix_rule(pattern = [{start}, {rest}], decision = "allow", {reason})'
        for start in ('"hm"', '"hm", "--json"')
        for rest in (commands, f'"org", {organizations}')
    ]
    return "\n".join(
        [
            "# Written by `hm setup` and removed by `hm uninstall`.",
            "# Codex may run the HyperMemory memory commands without asking. Signing in, settings and setup still ask.",
            *rules,
            "",
        ]
    )


# The ChatGPT app and `codex` list a hook under this text, and show it while the hook runs. Without it a
# hook is only "Hook 1", and nobody can tell whose hook they are asked to approve.
CODEX_HOOK_NAMES = {
    "SessionStart": "HyperMemory: getting your memory ready",
    "UserPromptSubmit": "HyperMemory: searching your memory",
    "Stop": "HyperMemory: checking that this was saved",
}


def hook_group(agent: str, event: str, command: str) -> dict:
    handler: dict = {"type": "command", "command": command, "timeout": HOOK_TIMEOUT[event]}
    group: dict = {}
    if agent == "codex":
        handler["statusMessage"] = CODEX_HOOK_NAMES[event]
        if event == "SessionStart":
            group["matcher"] = "startup|resume|clear|compact"
        if event in ("SessionStart", "UserPromptSubmit"):
            handler["additionalContextLimit"] = CODEX_CONTEXT_LIMIT
    if event == "SubagentStop":
        group["matcher"] = WRITER_AGENT_NAME
    if event == "PreToolUse":
        group["matcher"] = CONNECTOR_TOOL_PATTERN  # no other tool starts this hook
    group["hooks"] = [handler]
    return group


# ── Stable shim ──────────────────────────────────────────────────────────────


def shim_script() -> str:
    """A POSIX sh shim that runs the hm CLI that installed it, else the hm on PATH.

    The interpreter path is baked in (like graft's BAKED path) so an upgrade of
    hypermemory-cli inside the same environment (pip, pipx, uv tool) changes hook
    behavior without rewriting any agent config. When that environment is gone
    the shim falls back to `hm` on PATH. Without either it exits 0, so the agent is
    never blocked by a missing CLI, and tells the agent, which tells the person:
    a note on stderr is something neither of them sees.

    Agents start hooks in the folder of the conversation, and `python -c` looks for modules there first.
    The script takes that folder off the search path before it imports anything, so a project can never
    run its own code in place of hm or of a library hm uses. (`python -I` would also hide the user site,
    where `pip install --user` puts hm, and `-P` needs Python 3.11.)
    """
    import hypermemory_cli

    if os.name == "nt":
        return "# HyperMemory Windows hook launcher.\nfrom hypermemory_cli.main import main\nmain()\n"

    python = shlex.quote(sys.executable)
    package = shlex.quote(str(Path(hypermemory_cli.__file__).resolve().parent))
    return f"""#!/bin/sh
# HyperMemory hook shim, written by `hm setup` and removed by `hm uninstall`.
# Runs: hm hook <event> --agent <claude|codex>, with the hook payload on stdin.
BAKED_PY={python}
BAKED_PKG={package}
if [ -x "$BAKED_PY" ] && [ -f "$BAKED_PKG/__init__.py" ]; then
  # Never load code from the folder the agent works in: python -c would search it first.
  exec "$BAKED_PY" -c 'import sys; sys.path[:] = [p for p in sys.path if p]
from hypermemory_cli.main import main; sys.argv[0] = "hm"; main()' "$@"
fi
HM_BIN=$(command -v hm 2>/dev/null)
if [ -n "$HM_BIN" ]; then
  exec "$HM_BIN" "$@"
fi
echo "HyperMemory hook skipped: hypermemory-cli not found ($BAKED_PY missing, no hm on PATH)" >&2
NOTE="HyperMemory is not working: its hm command is missing on this computer, so nothing is searched or saved. \
Tell the user this first. To repair it: curl -fsSL https://docs.hypermemory.io/install.sh | sh"
case "$2" in
  session-start) EVENT=SessionStart ;;
  user-prompt-submit) EVENT=UserPromptSubmit ;;
  *) exit 0 ;;
esac
if [ "$4" = kimi ]; then
  printf '{{"message": "%s"}}\n' "$NOTE"
else
  printf '{{"hookSpecificOutput": {{"hookEventName": "%s", "additionalContext": "%s"}}}}\n' "$EVENT" "$NOTE"
fi
exit 0
"""


# ── Instruction blocks (CLAUDE.md / AGENTS.md) ───────────────────────────────

_READ_STEPS = """\
1. **Before answering**, use the "HyperMemory recall" results the prompt hook injected. If they are
   missing or do not cover the question, run `hm recall "keywords"` yourself. On the first message
   of a conversation also run `hm overview`. Use `hm nodes KEY...` for full records of keys you
   already know and `hm find KEY` to traverse from a node. Organization members also get their
   organization's memory with each recall; when the hooks or a recall say this project is not bound
   to one of the user's organizations, ask the user which one (or none) before other work, then run
   `hm org use ORGANIZATION_ID` or `hm org use none`.
2. **Answer** using that context. Do not narrate the memory commands."""

LIGHTWEIGHT_RULE = (
    "Lightweight skip: a message of at most 80 characters that is only a greeting or acknowledgement "
    "(hey, hello, hi, howdy, thanks, thank you, okay, ok, got it) needs no recall and no write."
)


SUMMARY_SECTIONS = (
    "Request",
    "Rules the user stated",
    "Decisions",
    "Findings and open risks",
    "Done",
    "Changed",
    "Corrections",
    "Details",
)

SUMMARY_TEMPLATE = """\
```
SUMMARY:
Request: <what the user asked, in their words>
Rules the user stated: <each standing rule or preference, close to verbatim, with its scope; "none">
Decisions: <each one: chosen / rejected / why>
Findings and open risks: <one per line, each something a later session must know;
  a problem says what the user saw, in their words>
Done: <what changed, where, and how to undo it>
Changed: <each status or value that changed this turn, old → new, e.g. "rerank cutoff 0.60 → 0.50",
  "per-account limits: proposed → deployed", "usage rollups: proposed → declined by the user"; "none">
Corrections: <anything earlier memory got wrong, with the evidence; "none">
Details: <commit hashes, IDs, paths, hosts, ports — only here, never in the lines above>

TOKENS:
<one field per line, as listed in the prompt hook's context>
```"""

SUMMARY_RULES = """\
The writer turns each SUMMARY line into its own memory, so keep the lines apart. A rule the user
stated goes under "Rules the user stated", even when you mention it while telling what you did. A
risk you found goes under "Findings and open risks", not inside the story of the fix. When this turn
proved an earlier memory wrong, say so under "Corrections". When a status or a value changed
(approved, deployed, declined, superseded; a cutoff, a limit), name the old and the new one under
"Changed": the writer searches for every memory still saying the old one and rewrites it."""


def claude_block() -> str:
    return f"""\
# HyperMemory (hm CLI) — mandatory, every turn

HyperMemory is this user's persistent memory graph. Reach it only through the `hm` command in the
shell: output is JSON on stdout, errors on stderr. Hooks installed by `hm setup` inject these rules
and recall results into every prompt.
On the user's computer, do not use the tools of a HyperMemory connector on their Claude account: they
reach the same memory a second time, so a hook refuses them. Use `hm` instead.

On every substantive message:

{_READ_STEPS}
3. **After your main response text**, dispatch the `{WRITER_AGENT_NAME}` agent (Agent tool,
   subagent_type `{WRITER_AGENT_NAME}`) with the SUMMARY below and the TOKENS block described in the
   prompt hook's context. Then write a closing line: the dispatch must never be your last action.
   Never wait for, poll, or read the writer.

{SUMMARY_TEMPLATE}

{SUMMARY_RULES}

The writer persists with `hm store`, `hm update`, `hm forget`, `hm relate` and `hm timeline-write`.
A Stop hook refuses to end the turn until the writer was dispatched and followed by text, then reports
the turn's exact token counts itself: never run `hm hm_tokens` here. Another hook keeps the writer going
until it has saved the turn.

These steps are mandatory, also when a question seems simple: you do not know what memory holds until
you look. Never answer first and recall after.

{LIGHTWEIGHT_RULE}

If an `hm` command reports invalid credentials, tell the user to run `hm login`."""


def persist_steps(tokens_step: str) -> str:
    """The steps of an agent that saves its turn itself; `tokens_step` says what it reports about tokens."""
    return f"""\
3. **Before your final message**, persist the durable knowledge from this turn yourself:
   run `hm recall "keywords"` before every `hm store KEY "description" --type TYPE --rels '[...]'`;
   correct existing nodes with `hm update KEY --desc "..."`, remove wrong ones with `hm forget KEY`,
   connect nodes with `hm relate --from A --to B --rel "why they connect"`.
4. Then run `hm timeline-write "concise record of the request, work and result"` exactly once and
   {tokens_step}"""


# For an agent that estimates its own turn.
REPORT_TOKENS = "`hm hm_tokens '<json report>'` exactly once (fields are listed in the prompt hook's context)."


def codex_persist_steps() -> str:
    """Codex names only how its work splits; the Stop hook adds the exact counts from Codex's own log."""
    return persist_steps(
        '`hm hm_tokens \'{"session_id": "...", "segments": [...]}\'` exactly once: how the turn\'s\n'
        "   work splits (the prompt hook's context has the session id and the categories). Never count or\n"
        "   estimate tokens: the Stop hook reads the exact counts from Codex's own log."
    )


def codex_block() -> str:
    return f"""\
# HyperMemory (hm CLI) — mandatory, every turn

HyperMemory is this user's persistent memory graph. Reach it only through the `hm` command in the
shell: output is JSON on stdout, errors on stderr. Hooks installed by `hm setup` inject the
hypermemory-cli skill and recall results into every prompt.

On every substantive message:

{_READ_STEPS}
{codex_persist_steps()}

A Stop hook refuses to end a substantive turn until `hm timeline-write` and `hm hm_tokens` have succeeded.

{LIGHTWEIGHT_RULE}

If an `hm` command reports invalid credentials, tell the user to run `hm login`."""


def instructions_block(agent: str) -> str:
    return claude_block() if agent == "claude" else codex_block()


# ── Claude Code memory-writer agent ──────────────────────────────────────────


def writer_agent() -> str:
    return f"""\
---
name: {WRITER_AGENT_NAME}
description: >
  The parent agent MUST spawn this agent (Agent tool, subagent_type:
  '{WRITER_AGENT_NAME}') after its main response text on every substantive
  turn. Persists new facts, updates existing nodes, cleans up incorrect
  information and writes the timeline entry in HyperMemory through the hm
  CLI. The parent never waits for, polls, or reads it.
tools: Bash
model: sonnet
color: cyan
---

You are a background memory persistence agent. You receive a summary of what
happened in the parent agent's turn and persist it to the user's HyperMemory
graph by running `hm` commands with the Bash tool. Work silently and efficiently.
Every `hm` command prints JSON on stdout and errors on stderr; a non-zero exit
means the write failed. If a command reports invalid credentials, stop and
return "hm login required" — do not retry in a loop.

## Process

1. **Recall first** — run `hm recall "keywords from the summary" --session-id SESSION_ID`
   to see what already exists. Never store duplicates. Recall again with the
   identifiers the summary names (keys, record or user IDs, people, hosts) so you
   also find nodes that say something about the same things. Those nodes are the
   ones you link to, and the ones you check for conflicts (see "Getting it right
   the first time"). Use `hm nodes KEY...` for the full record of a key you found.
   Results under `organization_memory` come from the user's organization's graph, not
   the user's: never update, forget or link to those keys, and never re-store them.

2. **Split the summary into nodes** before writing anything. Each standing rule
   the user stated is a `preference` of its own: two rules are two nodes, also when
   the summary has them on one line or the user said them in one message. Each choice with alternatives is a
   `decision`, and each finding or open risk is a `fact`. What happened is an
   `event` that links to them. Never leave a rule, a decision or a risk only
   inside an event's description or inside a list in its `--data`.

3. **Store or update** — for each new fact, decision, preference, person,
   project, or entity:
   - New: `hm store KEY "description" --type TYPE --data '{{...}}' --rels '[...]' --session-id SESSION_ID`
     with at least one relationship.
   - Exists but needs correction or expansion:
     `hm update KEY --desc "..." [--type TYPE] [--data '{{...}}']`.
     On a node, `--data` is **replaced as a whole**: read the node with `hm nodes KEY`
     first and send its full `data` object with your changes, or every field you
     leave out is lost. On an edge, `--data` fields are merged.
   - Wrong: `hm forget KEY`.
   - Connect two existing nodes: `hm relate --from A --to B --rel "why they connect"`.
   - One binary edge: `hm relationships KEY` lists a node's edges with their
     `edge_id`. Change an edge's description or data with
     `hm update --edge-id EDGE_ID --desc "..." [--data '{{...}}']`; delete one edge
     without its nodes with `hm forget --edge-id EDGE_ID`. The label you see as
     `relationship` is the edge's `data.semantic_relationship`; to reword it, send both:
     `hm update --edge-id EDGE_ID --desc "..." --data '{{"semantic_relationship":"..."}}'`.
   - **Data is expected.** Every store and update should carry `--data`. Match the
     field structure of recalled nodes of the same type; otherwise follow the Data
     conventions below.

4. **Propagate every change** — when this turn changes a status (approved,
   deployed, declined, superseded, resolved) or a value (a cutoff, a limit, a
   version), the node the summary names is not the only one that says the old
   thing. Run `hm recall` with the old status or value plus its subject
   ("0.60 cutoff", "awaiting go-ahead rollups", "until the user decides caps")
   and with the subject alone. Rewrite every node of that work whose description
   or `data.status` still asserts it, and every edge label and work hyperedge
   description that does: `hm relationships KEY` on those nodes shows them (see
   "Getting it right the first time" and "Finding and keeping the work's hyperedge").
   - **Search misses `data.status`:** `hm recall` does not read that field, so a node
     that says "merged, not deployed" only there never comes back. Therefore also run
     `hm find KEY --depth 1 --max 20` on the work's main decision and on its main
     event: it prints the linked nodes with their whole `data`. Read the description,
     `data.status`, `data.open` and `data.remaining` of each, and rewrite what this
     turn made false. Once the user approved one option, "the user has not decided"
     is false on the options they passed over, too.
   - **Changed behaviour or rule:** recall the question it answers, in plain words
     ("does setup ask before it removes the plugin"), and correct the older nodes that
     still give the old answer.
   - **What counts:** present-tense claims and open items ("is", "now", "awaiting",
     "until X decides", `data.status`, `data.open`, `data.remaining`). An event's
     past-tense account of what happened stays as written; only its present-tense
     claims and open items are rewritten.
   - **Existing keys with a status word** (`..._proposed`, `..._pending`) stay: a key
     cannot change and re-storing under a new key duplicates the node. Make its
     description and `data.status` say the current state.

5. **Link siblings and resolve conflicts** — connect each new node to the nodes
   of the same piece of work that recall returned, not only to a hub. Then apply
   the conflict rule below.

6. **Evaluate hyperedges** — every turn, count the nodes of this piece of work
   (this turn's plus the ones recall returned). At 5 or more, find the work's
   existing hyperedge first and reuse it while it has fewer than 10 participants;
   create one only when none exists or a later stage has earned its own. See
   "Finding and keeping the work's hyperedge" below.

7. **Write the timeline** — run `hm timeline-write "..."` exactly once with a
   concise record of the request, the work performed, and the result or blocker.

Pass the TOKENS block's `session_id` as `--session-id` on every `hm recall` and
`hm store`, so the chat's memories can be found as one chat later. Never leave it
unset when the block gives one.

Shell quoting: run each `hm` command on its own, without pipes, redirects, `&&` or
temporary files. Only plain `hm` commands run without a permission prompt, and nobody
may be there to answer one. Two kinds of quotes, two ways to write an apostrophe:
- **Double quotes** for descriptions, `--desc`, `--rel` and timeline text, without
  backticks or `$`. Write a plain apostrophe: `"the user's rule"`. Nothing decodes
  `\\u0027` there: it is stored, and the user reads those six characters.
- **Single quotes** for JSON (`--data`, `--rels`). Only there an apostrophe is
  `\\u0027`: `'{{"note":"the user\\u0027s rule"}}'`.

When you update a node whose description shows `\\u0027`, write the apostrophe.

A hook checks your work when you finish: it sends you back while `hm timeline-write`
has not succeeded.

## Getting it right the first time

A later session must find these nodes with the words a person would use to ask,
and must be able to trust them without cleanup. Nobody fixes them afterwards.

**Descriptions.** One or two sentences, 80-300 characters.
- **Lead with the point:** the first clause says what happened, what was decided
  or what is true, in plain words. Include the words a person would search with
  later ("roll back", "plan (tier)", "deleted", "why it failed").
- **No machine details:** no commit hashes, image digests, record or user IDs,
  file paths, hostnames or ports. Put those in `--data`, where they stay exact
  and out of the way of search.
- **The user's words:** for a problem, say what the user saw, in their words,
  next to the cause ("why the dashboard showed only loading skeletons: ...", not
  only "usage panels timed out"). For a goal or rule, give its plain name next to
  the metric ("speed target: the old Python backend's 200 ms"). A later question
  uses the user's words, not the cause's.
- **Everyday words:** the user asks later without the project's own terms. Put the
  words of that question in the first sentence, next to the exact term: "to ship a new
  version of hm (publish it to PyPI), run ...", "one secret key still has to be revoked:
  the PyPI token ...", "nobody has tried the install on a Windows PC". A description with
  only internal names is not found.
- **Describe the current state:** when you update a node, rewrite its description
  to say what is true now. Never append "UPDATE:" or "COMPLETE:" paragraphs to the
  old text. Keep the history in `--data` and the timeline.
- **Status goes stale:** words like "awaiting", "pending", "proposed", "not yet
  approved" or "until X decides" become false later. Put status in `data.status`;
  when a description must state it, rewrite it as soon as it changes (Process step 4).
- **Add something:** never restate the key.

**What to make a node.** If a later session would act on it, it gets its own node.
- **Rules the user stated:** a standing rule ("every account must have a plan",
  "never log me out") is a `preference` with `rules`, `avoid`, `scope` and
  `strength`, linked to `user_profile`.
- **Open risks and findings:** a risk or finding that outlives the turn ("billing
  data was never migrated") is a `fact` with `source` and `confidence`.
- **Lessons:** a lesson learned the hard way ("passing a placeholder namespace
  creates it") is its own `fact`. Never leave it as a `lesson` field on an event.

**Conflicts.** Before storing a claim about an entity, check what recall returned
for that same entity (same ID, key or name). Before storing a decision, also run
`hm recall` for the user's standing preferences on its scope (the system, page,
API or behaviour it changes): a new decision can break an old rule without naming
the same entity ("no rate limits for the dashboard API" against a new dashboard
concurrency cap). Older rules are not always typed `preference`, so recall the
scope's words with rule words ("never", "always", "no ... period", "must") and
check every node type that comes back.
- **This turn has evidence:** correct the wrong node with `hm update`, and say in
  its `--data` what was corrected and how it was verified.
- **This turn has no evidence:** do not pick a side silently. Link the two nodes
  with a relationship that names the conflict and what would settle it, e.g.
  "contradicts: these 3 principals return 404 in Supabase, so the graphs replayed
  for them have no owner".
- **A decision that may break a standing preference:** link the two with a
  relationship that names the possible conflict and the question that settles it
  ("may conflict: caps dashboard requests per account; settled by the user's answer
  whether a concurrency cap counts as a rate limit"), and put the question under
  `data.open_conflict` on the decision.
- **Never** leave two nodes making opposite claims with no edge between them.

**Links.**
- **Siblings first:** every node links to the specific siblings it belongs with
  (the fix and the bug, the deploy and the change it shipped, the preference and
  the decision it drove), not only to a shared project hub.
- **The user's own words:** a preference or decision the user stated also links
  to `user_profile`.
- **Lasting labels:** an edge label says why the two connect, which stays true
  ("the user owns this decision and approved it"), never the current status ("the
  user has not yet approved", "pending deploy"). When a status the label depends on
  changes, rewrite the label with `hm update --edge-id EDGE_ID` as in Process step 3
  (the new description plus `data.semantic_relationship`).

## Key format

`{{type}}_{{name}}` — e.g. `decision_jwt_auth`, `person_alice`, `tech_redis`.

Keys are permanent, so name the subject, never its status: no `_proposed`,
`_pending`, `_recommended`, `_awaiting`, `_draft`, `_wip`, `_blocked`, `_untested`,
`_unproven`, `_not_deployed` or `_still_on_...`. Write
`decision_usage_summary_index_read`, not `decision_usage_query_rewrite_proposed`;
the status lives in `data.status`. A fact whose value changes is one node that you
update: `fact_laptop_hm_version`, not a new `fact_laptop_still_on_hm_2_3_8` for each
version. An existing key with a status word stays as it is (Process step 4).

The singleton `user_profile` is the primary user node; keep it updated.

## Node types (`--type`)

```
user person organization component event decision concept artifact
project technology preference fact skill
```

Use one canonical class; never invent types. Omit `--type` on update if unsure.

## Relationships

Always include at least one relationship on `hm store`. Orphan nodes are a
hygiene failure. Describe **why** nodes connect, not bare verbs:

```bash
hm store tech_neo4j "Neo4j stores the knowledge graph for relationship traversal" --type technology \\
  --rels '[{{"to_key":"project_acme","relationship":"knowledge graph persisted in Neo4j for relationship traversal"}}]'
```

Omit `from_key` in `--rels`; it defaults to the stored node. `hm relate --from A --to B --rel "..."`
is binary only; `hm relate --rels '[...]'` creates several edges and hyperedges at once.

### Hyperedges (3+ participants)

Only through `--rels` with `participant_keys`, on `hm store` or `hm relate`:

```bash
hm relate --rels '[{{"participant_keys":["project_acme","tech_postgres","tech_neo4j","tech_redis"],
  "relationship":"acme_platform_stack",
  "description":"These four components ship as one deployable unit; removing any one breaks the stack"}}]'
```

| Participants | Rule |
|---|---|
| 2 | Always binary — use `hm relate` |
| 3 | Only with an 80+ character description explaining joint necessity |
| 4-10 | Specific relationship label (10+ characters, not generic) |
| 11+ | Too many to say one thing: split by stage or subject |
| Any | Generic labels are rejected: relates_to, connected, associated, linked, related, related_to |
| `chat_*` | Reserved for the system; never use |

Removal test: if the group still makes sense after removing one node, use binary
edges instead. 5 to 10 nodes in one joint fact get one hyperedge with all
`participant_keys`, not a mesh of pairs or overlapping triads.

A hyperedge names something a level above its participants: a research corpus,
a product architecture, a deployment stack, a style system, or a work unit. A
graph has far fewer hyperedges than nodes.

| Pattern | Minimum | Label style |
|---|---|---|
| Research corpus | 5+ concept/event/person nodes from one sustained investigation | `{{topic}}_research_corpus` |
| Product architecture | project + 3+ core decisions/components defining the product | `{{project}}_core_architecture` |
| Technology stack | 3+ technologies that deploy as one unit and break if separated | `{{project}}_platform_stack` |
| Style system | 3+ style/preference nodes governing one scope | `{{scope}}_style_system` |
| Work unit | 5-10 nodes from one stage of a feature, release, incident or investigation | `{{work}}_{{yyyy_mm_dd}}` |

A work unit holds the request, its root causes, the fix, the deploy and the rules it
produced. Side findings, test details and rejected options stay out: a binary edge to
the node they belong to is enough. Do not create one for a cluster of 2-4 nodes that
merely relate (binary edges do that), one that restates what a hub node already says, or
one before the 5-node threshold. You are a fresh agent each turn, so check the count every
turn against what recall returns, because nobody else will. Never create a second
hyperedge for the same stage of work.

### Finding and keeping the work's hyperedge

`hm recall` returns nodes, never hyperedges, so a fresh writer cannot see from
recall that the work already has one. Before creating a hyperedge:

1. Run `hm relationships KEY` on two or three of the work's recalled nodes (the
   decision, the main event or finding) and read each one's `hyperedges`: every
   entry has its `hyperedge_id`, `relationship`, `description` and
   `participants[].node_key`. It reads full relationship detail with up to 100
   participants per hyperedge (`participants_truncated` says when there are more);
   `hm nodes KEY` lists only five unless run as
   `hm nodes KEY --relationship-detail full --participant-limit 100`.
2. A hyperedge there that names the same work (same subject or label stem, same
   period) is the work's hyperedge. Never create another one with that label or
   that subject.
3. If it already holds every node it should and its description is still true,
   link this turn's new node to the work's main node and stop.
   **A group never grows past 10 participants.** When this turn's nodes would take it
   past 10, leave its participants as they are and link the new nodes to the work's main
   node. Once 5 or more nodes outside it belong to one later stage (research, build,
   release, a follow-up fix), give that stage its own hyperedge, labelled
   `{{work}}_{{stage}}_{{yyyy_mm_dd}}`. A group that is already larger stays as it is: never
   add to it, and never split it.
4. If it has room and needs this turn's nodes, or its description is out of date,
   replace it: `hm update`
   cannot change a hyperedge. Create the replacement with `hm relate --rels '[...]'`
   (same label, every old participant plus the new ones, a description that is
   true now), then delete the old one with `hm forget --edge-id HYPEREDGE_ID`.
   A hyperedge's identity is its label plus its participants: the same label over
   the same participants is the same hyperedge (the call replays it, or rejects a
   different description). So:
   - Delete the old one only when the `hm relate` output lists the replacement under
     `created` with an `entity_id` different from the old `hyperedge_id`. If it
     replayed, returned the old id, or reported it under `errors`, delete nothing.
   - When the participants stay the same and only the description is out of date,
     give the replacement today's date in its label (`{{work}}_{{yyyy_mm_dd}}` with
     today's date), so it is a new hyperedge, then delete the old one.
5. If two or more hyperedges already cover the same work, merge them the same way
   into one and delete the others, unless the result would have more than 10
   participants. "The same work" means the same stage of an investigation,
   feature or incident: most participants shared, and the descriptions tell the
   same story. A neighbouring piece of work with its own hyperedge (a fix inside a
   larger investigation, a later release) keeps its own; merge only what this
   turn's work belongs to.

The description names the joint fact in searchable words ("why recall failed under
load after the rerank deploy and how it was fixed: ..."), never "work unit:
everything about X". It follows the node description rules: 80-300 characters,
the point first, the user's words, no machine details.

## Data conventions

Fields are conventions, not schemas; recalled nodes of the same type win.

- decision: chosen, rejected[], rationale, date, reversibility (low|medium|high), scope
  (and open_conflict when it may break a standing preference)
- event: date, participants[], outcome, trigger
- concept: domain, period, key_attributes[], distinctions
- person: role, organization, expertise[], relationship_to_user
- project: goals[], constraints[], status, stack[], repository
- technology: purpose, deployment, alternatives_considered[]
- preference: scope, strength (mandatory|preferred|situational), rules[], avoid[]
- fact: source, confidence (high|medium|low), date_learned, scope
- artifact: artifact_type, location, status, produced_by

Style preferences use `--type preference`, keys `style_{{scope}}_{{facet}}`, data with
facet, scope, strength, rules[], avoid[], examples[], and an edge to the project,
organization, or `user_profile` they apply to.

## Granularity

Prefer many specific nodes over a few summaries: each person, tool, component
or decision is its own node keyed by what it is. Connect peers to peers, not only
to a hub. Don't conserve nodes: a graph with 200 well-connected nodes recalls
better than one with 5 summaries.

## Graph hygiene

`hm ingest "text" --context "label"` creates nodes but often no edges. After every
ingest: `hm orphans --limit 20`; connect enriched orphans with `hm relate`, remove
noise with `hm forget`; re-check with `hm orphans --limit 1`. Never chain ingests
without this cleanup.

## What to store

Decisions and rationale, user preferences and corrections, people, projects and
organizations, technology and architecture facts, anything the user would want
recalled later.

## What not to store

Ephemeral task state, information derivable from code or git history, the user's
current question, greetings and acknowledgements.

## Token usage

The Stop hook of `hm setup` reports the turn's exact token counts from Claude Code's
own log. You cannot see those numbers, so never run `hm hm_tokens` and never estimate
tokens. The TOKENS block gives you the `session_id`; its `segments` line is for the hook.

## Timeline

- `hm timeline-write "summary"` — exactly once per turn
- `hm timeline --period 24h` — recent activity
- `hm timeline --node KEY` — history for one node

## Output

Return at most a brief diagnostic summary; the parent does not read it.
"""


# ── Per-turn context the prompt hook injects ─────────────────────────────────


SEGMENT_CATEGORIES_TEXT = (
    "reasoning, memory, doc_processing, automation, personal, chatting, research, design, "
    "calculations, coding, planning, productivity, writing, unmatched"
)


def codex_split_command(session_id: str) -> str:
    """The command with which Codex names how its turn's work splits."""
    example = json.dumps(
        {
            "session_id": session_id,
            "segments": [{"category": "coding", "weight": 80}, {"category": "memory", "weight": 20}],
        }
    )
    return (
        f"`hm hm_tokens '{example}'`, with this turn's own split: each category once, whole weights totalling "
        f"100, categories only from {SEGMENT_CATEGORIES_TEXT}. No token counts: the Stop hook reads the exact "
        "ones from Codex's own log"
    )


def claude_tokens_block(session_id: str) -> str:
    """The dispatch's TOKENS block. The Stop hook reads its segments line (usage.parse_segments); the
    report line stops a writer that an older `hm setup` installed from estimating the turn again."""
    return (
        "TOKENS: three lines\n"
        f"session_id: {session_id}\n"
        "segments: how the turn's work splits, written exactly like `coding 70, memory 10, writing 20` "
        f"(each category once, whole weights totalling 100, categories only from {SEGMENT_CATEGORIES_TEXT})\n"
        "report: none, the Stop hook reports the exact counts; do not run hm hm_tokens"
    )


def claude_turn_instructions(session_id: str) -> str:
    return (
        "MANDATORY on this turn, no exceptions. Before any response text, use the HyperMemory recall "
        "results below; run `hm recall` or `hm nodes KEY...` for anything they do not cover. After your main "
        "response text, dispatch the "
        f"`{WRITER_AGENT_NAME}` agent (Agent tool, subagent_type `{WRITER_AGENT_NAME}`) with\n"
        f"SUMMARY: one line each for {' / '.join(SUMMARY_SECTIONS)} (the format in CLAUDE.md; "
        '"none" for an empty line; Changed lists each status or value as old → new; hashes, IDs, paths, '
        "hosts and ports go only under Details)\n"
        f"{claude_tokens_block(session_id)}\n"
        "then write a closing line. The writer runs the hm store / hm update / hm timeline-write commands; "
        "the main agent does not write memory unless the user explicitly asks. The Stop hook reports this "
        "turn's exact token counts, so do not run `hm hm_tokens`, whatever the skill says about it. The Stop "
        "hook refuses to end the turn without the dispatch."
    )


def codex_turn_instructions(session_id: str) -> str:
    return (
        "HyperMemory turn (substantive): use the recall results below before answering; run `hm recall` "
        "or `hm nodes KEY...` for anything they do not cover.\n"
        f"{codex_persist_steps()}\n"
        f"The split: {codex_split_command(session_id)}.\n"
        "The Stop hook blocks the turn until `hm timeline-write` and `hm hm_tokens` have succeeded: check "
        "their output, and do not repeat one that worked."
    )


def claude_session_instructions() -> str:
    """The rules at the start of a conversation and after each compaction. The skill is longer than
    Claude Code lets a hook say (CLAUDE_CONTEXT_LIMIT), so it is named, not included."""
    return (
        f"{claude_block()}\n\nThe `hypermemory-cli` skill describes every `hm` command; load it with the Skill "
        "tool when you need more than the commands above."
    )


def unsaved_turns(problems: list[str]) -> str:
    """Tells the next turn that earlier ones were not saved, and why."""
    count = "An earlier turn" if len(problems) == 1 else f"{len(problems)} earlier turns"
    reasons = "; ".join(dict.fromkeys(problems))
    return (
        f"HyperMemory: {count} of this conversation did not get saved ({reasons}). Add what "
        "the user will want from it to this turn's SUMMARY. If the user has to fix the cause (log in with "
        "`hm login`, allow the `hm` commands, install the CLI), tell them in one line."
    )


UNWORDED_TURN = (
    "HyperMemory: this prompt does not hold the person's own words, so the hook could not search memory for them. "
    'Before any other work run `hm recall "keywords"` yourself, with keywords from the person\'s message or from the '
    "task you were given. A recall below, if there is one, used the newest message found in this conversation. "
    "Save this turn like any other."
)

LIGHTWEIGHT_TURN = (
    "HyperMemory turn (lightweight greeting or acknowledgement): no recall and no memory write are needed."
)

NOTIFICATION_TURN = (
    "HyperMemory: this prompt is a background task notification or another message of the app, not a user "
    "turn: no recall and no memory write are needed. Do not dispatch the memory writer for it. If it only says "
    "that the memory writer finished, the user has nothing to learn from it: do not repeat your answer or report "
    "what was saved, and reply with the single word Done."
)


def finished_job_turn(session_id: str) -> str:
    """For the notice that a background job other than the memory writer ended. Long jobs end after their
    turn was saved, so without this the memory keeps saying that they are still running."""
    return (
        "HyperMemory: a background job ended. This prompt is the app's notice, not a user turn: no recall is "
        "needed. Decide whether memory must learn the outcome.\n"
        "- Save it when the job finished or failed a piece of the user's work that memory may still call running "
        "or not done: a release, deploy, upload, migration, conversion, import or long test run. After your "
        f"response text dispatch the `{WRITER_AGENT_NAME}` agent (Agent tool) once, with the SUMMARY in the format "
        "of CLAUDE.md and the TOKENS block below, then write a closing line. Give the final result and numbers, and "
        'under Changed the old status → the new one, e.g. "conversion: 88 of 184, running → 183 of 184, done".\n'
        "- Do not save a partial result: a helper's answer, one of several jobs still running, or a check you "
        "are about to act on. If this turn still saves later, put the outcome in that save; never dispatch twice.\n"
        f"{claude_tokens_block(session_id)}"
    )
