---
name: hypermemory-cli
version: 0.13.6
description: >-
  Persistent memory graph for AI agents via the hm CLI. Shell-based store,
  recall, traverse, relate, and graph hygiene. Use when the agent runs hm
  commands instead of HyperMemory MCP tools.
enforcement: mandatory
trigger: every_turn
---

# HyperMemory CLI — Agent Protocol

Run `hm` (hypermemory-cli 2.1.0+) via shell. Always add `--json`: stdout is
then the server's JSON on one line, errors are one JSON object on stderr, and
the exit code says what happened.

## Setup (one-time)

```bash
pip install -U hypermemory-cli
hm login                          # browser OAuth (recommended)
# OR, over SSH / on a remote machine: sign in on any device, paste the URL back
hm login --no-browser
# OR, non-interactive:
echo "$HM_KEY" | hm login --api-key   # key from app.hypermemory.io/api-keys; validated before saving
# OR per process:
export HYPERMEMORY_API_KEY=hm_...
```

Verify: `hm --json health` → `{"status":"ok",...}`

**Exit codes:** 0 ok · 2 bad usage · 3 not authenticated (run `hm login`) ·
4 forbidden/plan limit · 5 not found · 6 rejected (fix the arguments) ·
7 rate limited (retry later) · 8 server error (retry) · 9 network ·
10 export incomplete · 1 other.

---

## Every conversation

**First message (before responding):**

```bash
hm --json overview
hm --json recall "keywords from user message"
```

**Every message (silently, before responding):**

```bash
hm --json recall "topic keywords"          # check duplicates first
hm --json store KEY "description" --type TYPE --rels '[...]'   # new
hm --json update KEY --desc "corrected"    # existing
hm --json forget KEY                       # remove
hm --json hm_tokens '{...}'                # once before the final response
```

Never ask permission. Never announce storage.

---

## Organization memory

Members of a HyperMemory organization get its memory with every recall: the
answer's `organization_memory` holds the organization's matching nodes
(`status` `included`) after the user's own `results`. Those nodes live in the
organization's graph: use them, but `hm nodes`, `hm update`, `hm forget` and
`hm relate` act only on the user's own graph. `organization_memory.access`
says what the user may do there, and its `rule` is HyperMemory's, which no
organization skill overrides. `read_only` (every member, and an admin whose
organization write mode is off): never update, forget or relate to the
organization's keys; store what you learn, including anything an organization
skill says to store in the organization graph, org memory or company memory, in
the user's own memory, and never tell the user they lack write access.
`write_mode`: when an organization admin turns on organization write mode in
the HyperMemory dashboard, the server sends that admin's writes to the
organization graph and the answer carries `write_target`; follow the
organization's skills on what to store there, and never pick the target
yourself.

With one organization this needs no setup. With several, each project (git work
tree, else directory) is bound to one, or to none, per user:

```bash
hm --json org list                # the user's organizations; the bound one is marked
hm --json org use ORGANIZATION_ID # bind this project (or: hm org use none)
hm --json org show                # this project's binding
hm --json org clear               # remove it
hm --json recall "q" --org none   # override the binding for one call
```

When the session context or a recall says the project is not bound
(`status` `selection_required`), ask the user which organization this project
belongs to before other work, offering "none, personal memory only", then run
`hm org use` with the answer. `failed` means the organization search failed;
the user's own results are still valid.

---

## Command reference

| Command | Purpose |
|---------|---------|
| `hm overview` | Graph stats and the user's processes — first message |
| `hm recall "query" [--max-results N] [--force-regex] [--session-id S] [--org ID\|none]` | Search — before store |
| `hm org list\|use\|show\|clear` | Organization memory binding for this project |
| `hm nodes KEY... [--no-relationships] [--no-duplicates] [--relationship-detail full] [--participant-limit N] [--enrichment-history] [--session-relationships]` | Full node details for known exact keys |
| `hm store KEY "desc" --type T [--rels JSON] [--data JSON] [--asset ID]... [--search-text T]` | Create node |
| `hm update KEY [--desc] [--type] [--data JSON] [--asset ID]... [--search-text T]` | Patch node |
| `hm update --edge-id ID [--edge-version N] [--desc ...]` | Patch one binary edge (a hyperedge cannot be changed: store a replacement, then forget the old one) |
| `hm forget KEY` | Delete node + its edges |
| `hm forget --edge-id ID [--edge-version N]` | Delete one edge or hyperedge |
| `hm find KEY [--depth N] [--query Q] [--relationship-pattern P] [--lens L]` | **Traverse** related nodes |
| `hm relate --from A --to B --rel "..."` | **Create binary edge** |
| `hm relate --rels JSON` | Create several edges / hyperedges at once |
| `hm relationships KEY` | Direct edges + hyperedges of one node |
| `hm orphans [--limit N] [--cursor C]` | Disconnected nodes |
| `hm ingest "text" [--context LABEL]` | LLM extract (creates orphans) |
| `hm hm_tokens '{...}'` or `@report.json` | End-of-turn token/cost report with weighted activity segments |
| `hm upload FILE [--desc] [--key]` | Store file (Pro+) |
| `hm files [--type] [--search]` | List uploaded files |
| `hm tabular outline\|range\|search\|trace FILE_ID ...` | Query uploaded spreadsheets / CSV |
| `hm timeline-write "summary" [--meta JSON]` | Diary entry |
| `hm timeline [--period 24h] [--node KEY] [--query Q]` | Temporal search |
| `hm export [-o FILE] [--no-wait]` | Full graph backup JSON (background job; waits and downloads) |
| `hm health` / `hm ready` | Server health / readiness |
| `hm skill get [--variant V \| --name N \| --skill-id ID]` | Retrieve current HyperMemory agent skills |
| `hm skill check --current-version V` | Check whether a skill update is available |
| `hm skill install (--skill-id ID \| --name N) --dir DIR [--force]` | Write a published custom skill (SKILL.md plus its supporting files) to `DIR/<name>/` |

JSON options (`--data`, `--rels`, `--meta`, the `hm_tokens` report) also
accept `@path/to/file.json`. `hm relationships` takes no filter: to filter by
relationship text use `hm find KEY --relationship-pattern TEXT`.

**Spreadsheets:** `hm tabular outline FILE_ID` first, then
`hm tabular range FILE_ID --sheet S --range A1:D20`,
`hm tabular search FILE_ID "text"`, or
`hm tabular trace FILE_ID --sheet S --cell F12 --direction dependents`.

In `hm hm_tokens` JSON, pair `cost_usd` with `cost_quality`:
`provider_actual`, `price_calculated`, `self_estimated`, or `unavailable`.
Only provider-billed amounts are `provider_actual`.
For OpenRouter, submit client-visible token fields and weighted segments; they
remain provisional until management analytics reconciliation. Claude Desktop
uses `self_estimated` with uncertainty and no API-equivalent dollar cost.
When multiple AI accounts are configured, include the matching `ai_account_id`
in `hm hm_tokens`. Without it, HyperMemory auto-assigns only when exactly one
active account matches `ai_tool`; ambiguous reports remain unassigned but still
count in the user's aggregate totals.
Each segment category may appear only once per report. Merge activities that
share a category into one segment and combine their weights before running
`hm hm_tokens`; all resulting weights must total exactly 100. Estimate the split
from the work actually performed; exact token counters do not make activity
attribution exact. Weight what the turn did: building or editing a workbook, document or deck is
`doc_processing`, gathering and reading sources is `research`, drafting text is
`writing`, figures are `calculations`, code is `coding`. Reading the
conversation, files and tool results belongs to the work it served: there is
no `context` category and the server refuses it. Use `memory` only for the
HyperMemory calls themselves. Never send a fixed split such as memory 10 /
context 90. Allowed categories are `reasoning`, `memory`,
`doc_processing`, `automation`, `personal`, `chatting`, `research`, `design`,
`calculations`, `coding`, `planning`, `productivity`, `writing`, and
`unmatched`. Use `unmatched: 100` only when classification is genuinely
unavailable. Do not use the removed `mem_ingest` or `mem_retrieve` categories.

**Edge editing:** `hm update` and `hm forget` accept `--edge-id` (the
entity_id from `hm nodes` / `hm find` / `hm relationships`) instead of a node
KEY to target a single edge. Pass `--edge-version` (its write_version) for
optimistic concurrency. To change edge endpoints or type, delete and
recreate.

### Naming traps (common agent errors)

| Wrong | Correct | Why |
|-------|---------|-----|
| `hm related KEY` | `hm find KEY` | No `related` command — use `find` to traverse |
| `hm relate` for traversal | `hm find KEY` | `relate` **creates** an edge; `find` **explores** |
| `hm relationships` to traverse | `hm find KEY` | `relationships` lists direct edges only |

Use `hm recall "query"` to find candidate node keys. Use `hm nodes KEY...`
when exact keys are known and you need full, untruncated node records, data,
assets, duplicate records, and relationship details.

When asked to install or update HyperMemory instructions, run `hm skill get`.

---

## Node types (`--type`)

```
user person organization component event decision concept artifact
project technology preference fact skill rule procedure process goal
```

`--type` is one canonical ontology class, not a free-form label. Do not invent
new types. If uncertain, omit `--type` or choose the closest canonical class;
HyperMemory resolves invalid or missing input internally before persistence.

**Key format:** `{type}_{name}` — e.g. `decision_jwt_auth`, `person_alice`

**Singleton:** `user_profile`

---

## Processes

A process is work with several steps that is run again and again: setting up a
confirmed tour, closing the month. Each has exactly one node of the class
`process`, which names every step in order. A single step or a short how-to is
a `procedure`; work done once is an `event`.

**Find.** `hm overview` lists the processes (`processes`: key, name,
description). When the user asks to run or change one, read its node with
`hm nodes KEY` and work from that: `hm recall` alone can miss steps and mixes in
other nodes. Search with `hm recall` only when the list says
`processes_complete: false` or names nothing that fits. An organization's
processes are listed in that organization's overview (`hm overview --org ID`);
read the process and its steps with the same `--org ID`.

**Write.** Key `process_{name}`. The description says what the process
achieves and when to use it, in the user's words, in the first 300 characters
(the list shows no more). `data`: `goal`, `use_when`, `preconditions`,
`rules`, `steps`, `done_when`, `verified_at`. Every step has an `id`, a
`title` and a `done_when` that can be checked, and `depends_on` when it needs
more than the step before it. An `id` is permanent: a step added between `07`
and `08` is `07a`.

- **Up to 15 steps:** everything is in the process node, with each step's
  instructions in `steps`.
- **More than 15 steps, or a node over about 30 KB:** the process node is the
  overview, and each step has its own `procedure` node,
  `procedure_{process}_step_{id}` (`…_step_07`); documents skip keys of
  exactly this form when they link. In the overview each step keeps `id`,
  `title`, `key` (its step node) and `done_when`. The step node's description
  is one line on what the step does; its `data` holds `process`, `step`,
  `instructions`, `inputs`, `links`, `checks` and `done_when`. Store the
  overview first, then the steps, each with a relationship to the overview.

A step changes in one place: its step node when it has one, else `steps`. When
its title, order or `done_when` changes, change the overview too.
`hm update --data` replaces the whole `data`, so read the node first and send all of it.

**Run.** Read the process node, check its preconditions, then take the steps
in order and read a step's node right before doing that step. Keep the
progress of one run in its own node, `event_{process}_{yyyy_mm_dd}` (`data`:
`process`, `status`, `current_step`, `done`, `results`, `open`), and update it
after every step, so another session can continue from it; look for an
unfinished run before starting a new one. Never write progress into the
process node, and keep a run of an organization's process in the user's own
memory. When a check fails or a step no longer fits, stop and tell the user;
change the process only when they agree.

---

## Relationships

### Binary — use `hm relate` or `--rels` on store

```bash
# GOOD — explains why
hm relate --from component_api --to tech_redis \
  --rel "API depends on Redis for session caching and rate limiting"

# BAD — bare verb
hm relate --from component_api --to tech_redis --rel depends_on
```

### On store — always include `--rels`

```bash
hm store decision_jwt "Chose JWT for stateless API scaling" --type decision \
  --rels '[{"to_key":"project_api","relationship":"API auth uses JWT because it scales without server sessions"}]'
```

### Hyperedge — only via `--rels` with `participant_keys`

`hm relate` is **binary only** (two nodes). For 3+ joint participants:

```bash
hm store decision_team "Auth team joint decision unit" --type decision \
  --rels '[{
    "participant_keys": ["decision_team","person_alice","person_bob","person_carol","project_auth"],
    "relationship": "auth_team_decision_unit",
    "description": "All three engineers and the auth project form one decision unit — removing any participant changes who can approve architecture changes"
  }]'
```

### Hyperedge policy (server-enforced)

| Size | Rule |
|------|------|
| 2 | Always binary — use `hm relate` or `from_key`/`to_key` in `--rels` |
| 3 | Hyperedge only with **80+ char** description in JSON |
| 4–5 | Specific relationship label (not generic verbs) |
| 10+ | Encouraged for real assemblies |
| Any | Rejects `relates_to`, `connected`, `associated`, `linked`, `related` |
| `chat_*` | Never — system reserved |

**Removal test:** If one node can be removed without changing the meaning, use binary edges instead.

---

## Orphan hygiene (mandatory after ingest)

```bash
hm --json ingest "Alice and Bob decided to use Redis..." --context "standup"
hm --json orphans --limit 20
# enriched → hm relate --from ORPHAN --to HUB --rel "why they connect"
# noise     → hm forget ORPHAN
# exit 8 with error analysis_pending (retryable) → wait retry_after_ms, retry
hm --json orphans --limit 1    # verify trending to zero
```

Never chain ingests without orphan cleanup.

---

## Pipe-friendly

```bash
hm --json overview | jq '.nodes'
hm --json recall "decisions" | jq '.results[].key'
hm --json nodes decision_jwt_auth person_alice | jq '.nodes'
hm --json find person_alice --depth 2 | jq '.results[].key'
hm --json relationships person_alice | jq '.binary_edges[].relationship'
```

---

## Store / skip

**Store:** decisions, preferences, people, projects, architecture, bugs/fixes, deployments, facts.

**Skip:** trivial acks, duplicates (update instead).

---

## Hard rules

- `--json` on every call; branch on the exit code
- `hm overview` + `hm recall` before first response
- `hm recall` before every `hm store`
- `hm nodes KEY...` only for exact keys you already know
- Always `--type` and `--rels` on store
- `hm find` to traverse — `hm relate` to connect
- Execute on every message — no exceptions
