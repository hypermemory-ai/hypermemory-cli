<p align="center">
  <a href="https://hypermemory.io"><img src="https://raw.githubusercontent.com/hypermemory-ai/hypermemory-cli/main/assets/banner.png" alt="HyperMemory" width="100%"></a>
</p>

<h1 align="center">Your AI forgets everything between conversations.<br>HyperMemory fixes that.</h1>

<p align="center">
  <strong>Persistent memory for AI agents, built on hypergraph technology.</strong><br>
  One command gives Claude Code, Codex and your other coding agents a long-term memory that you own.
</p>

<p align="center">
  <a href="https://pypi.org/project/hypermemory-cli/"><img src="https://img.shields.io/pypi/v/hypermemory-cli?label=CLI&color=0a84d0" alt="CLI version on PyPI"></a>
  <img src="https://img.shields.io/badge/Python-3.10%2B-3776ab?logo=python&logoColor=white" alt="Python 3.10 or newer">
  <img src="https://img.shields.io/badge/Agent-Skills-ff4f8b" alt="Agent Skills">
  <img src="https://img.shields.io/badge/OAuth-2.1-eb5424" alt="OAuth 2.1">
  <a href="https://github.com/hypermemory-ai/hypermemory-cli/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-4c9f0a" alt="Apache 2.0 license"></a>
</p>

<p align="center">
  <a href="https://hypermemory.io">Website</a> ·
  <a href="https://docs.hypermemory.io">Documentation</a> ·
  <a href="https://docs.hypermemory.io/quickstart">Quickstart</a> ·
  <a href="https://app.hypermemory.io">Dashboard</a> ·
  <a href="https://github.com/hypermemory-ai/hypermemory-cli/blob/main/docs/reference.md">Command reference</a>
</p>

---

Every conversation with an AI starts from zero. You explain the project again, repeat your preferences, and lose the reasons behind last week's decisions. HyperMemory keeps them, and brings back what matters before your agent answers.

- **It happens by itself.** Your agent recalls before it answers and saves what it learned afterwards. You don't have to ask.
- **One memory for every tool.** What Claude Code learns on Monday, Codex knows on Wednesday. Switch models without starting over.
- **It remembers why.** Decisions stay linked to the people, reasons and events behind them.
- **It is yours.** Your memory belongs to you, not to an AI vendor. Take all of it with you: `hm export -o memory.json`.

## Install

```bash
curl -fsSL https://docs.hypermemory.io/install.sh | sh
```

For macOS and Linux (on Windows, run it inside [WSL](https://learn.microsoft.com/windows/wsl/install)). It installs `hm`, signs you in or lets you create a [free account](https://app.hypermemory.io), sets up every supported agent it finds, and checks that it all works. It asks before it installs anything besides HyperMemory, and you can [read the script](https://github.com/hypermemory-ai/hypermemory-cli/blob/main/install.sh) first.

**Try it.** Restart your agent and tell it something:

> I prefer short status updates with the decision first.

Then start a new conversation and ask:

> How do I like my status updates?

<details>
<summary><strong>Other ways to install, update and uninstall</strong></summary>

<br>

```bash
# Only the agents you name
curl -fsSL https://docs.hypermemory.io/install.sh | sh -s claude codex

# With a Python tool you already use
uv tool install hypermemory-cli      # or: pipx install hypermemory-cli
hm login                             # on a server: hm login --no-browser
hm setup all                         # add --dry-run to see the changes first

# Later
hm install --update                  # newest version, and refresh your agents
hm doctor                            # check sign-in, API and every agent
hm uninstall                         # remove everything; your memories stay in your account
```

</details>

## How you use it

### With your agents

After setup you just work as usual. On every message except a quick "thanks", HyperMemory searches your memory and hands the results to the agent before it answers. When the turn ends, what is worth keeping is saved.

| Agent | Set up with | How it connects |
|---|---|---|
| **Claude Code** | `hm setup claude` | Hooks, a skill and a background memory writer |
| **Codex** | `hm setup codex` | Hooks and a skill |
| **Hermes Agent** | `hm setup hermes` | Native memory provider ([details](https://github.com/hypermemory-ai/hypermemory-cli/blob/main/docs/agents/hermes.md)) |
| **Kimi Code** | `hm setup kimi` | Hooks and a skill ([details](https://github.com/hypermemory-ai/hypermemory-cli/blob/main/docs/agents/kimi.md)) |
| **OpenClaw** | `hm setup openclaw` | Native plugin ([details](https://github.com/hypermemory-ai/hypermemory-cli/blob/main/docs/agents/openclaw.md)) |

Using Claude chat, ChatGPT, Cursor or another MCP client? They [connect over MCP](https://docs.hypermemory.io/connect/mcp-oauth) to the same memory.

### From your terminal

```bash
# Save a person and a decision
hm store person_alice "Alice, senior backend engineer" --type person
hm store decision_jwt "We chose JWT over session cookies for auth" --type decision

# Connect them, and say why
hm relate --from person_alice --to decision_jwt \
  --rel "Alice drove the JWT decision because it scales without shared session state"

# Ask in your own words
hm recall "why did we pick JWT?"

# Follow the connections, or look back in time
hm find person_alice --depth 2
hm timeline --period 7d
```

### In scripts and CI

Every command takes `--json`, writes data to stdout and errors to stderr, and has stable exit codes.

```bash
export HYPERMEMORY_API_KEY=hm_YOUR_KEY
hm --json recall "release checklist" | jq -r '.results[].key'
hm timeline-write "Deployed v2.3 to production" --meta '{"release":"2.3"}'
```

There is more: files and spreadsheets, organization memory, agent skills and exports. See the [command reference](https://github.com/hypermemory-ai/hypermemory-cli/blob/main/docs/reference.md), or run `hm help`.

## How it works

HyperMemory stores knowledge as a **hypergraph**. A **node** is one thing worth remembering: a person, a decision, a preference. An **edge** connects two nodes and says why. A **hyperedge** connects three or more at once, so a whole event stays in one piece:

```text
[ Sarah, Marcus, API v2, Q3 planning ]  "Q3 planning approved API v2"
```

An ordinary graph would need several separate links for that, and would lose the fact that they belong together.

**Writing.** New information becomes nodes, and is connected to what you already know.

<p align="center">
  <img src="https://raw.githubusercontent.com/hypermemory-ai/hypermemory-cli/main/assets/how-writing.png" width="760" alt="Writing, a two stage process. Your message becomes a node, is analyzed, connected to other nodes and joined to hyperedges. The AI's answer then updates the nodes, edges and connections, and places them in a larger context.">
</p>

**Reading.** Recall searches in several ways at once, then ranks what it finds.

<p align="center">
  <img src="https://raw.githubusercontent.com/hypermemory-ai/hypermemory-cli/main/assets/how-reading.png" width="760" alt="Reading, a three axis memory search. The agent's request is searched by words, by relations and by fuzzy matching. All memories are scored and weighted, and the AI receives the most relevant ones.">
</p>

## Technical benefits

| &nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp; | Benefit | What it gives you |
|:---:|---|---|
| <img src="https://raw.githubusercontent.com/hypermemory-ai/hypermemory-cli/main/assets/icons/search.png" width="44" alt=""> | **Hybrid recall** | Semantic search finds meaning and BM25 keyword search finds exact names and codes, both in parallel. |
| <img src="https://raw.githubusercontent.com/hypermemory-ai/hypermemory-cli/main/assets/icons/rank.png" width="44" alt=""> | **Ranked, not padded** | Results are fused, re-ranked by a cross-encoder and cut at a relevance floor, so your agent's context is spent on what matters. |
| <img src="https://raw.githubusercontent.com/hypermemory-ai/hypermemory-cli/main/assets/icons/graph.png" width="44" alt=""> | **Context included** | Each result arrives with its strongest relationships, not as an isolated snippet. |
| <img src="https://raw.githubusercontent.com/hypermemory-ai/hypermemory-cli/main/assets/icons/connect.png" width="44" alt=""> | **True hyperedges** | One relationship can join up to 256 nodes, each with its own role. |
| <img src="https://raw.githubusercontent.com/hypermemory-ai/hypermemory-cli/main/assets/icons/timeline.png" width="44" alt=""> | **Time-aware** | Everything is timestamped, and a searchable timeline records what changed and when. |
| <img src="https://raw.githubusercontent.com/hypermemory-ai/hypermemory-cli/main/assets/icons/agent.png" width="44" alt=""> | **Runs on every turn** | Recall runs from the agent's own hooks or plugin, so it does not depend on the model remembering to do it. |
| <img src="https://raw.githubusercontent.com/hypermemory-ai/hypermemory-cli/main/assets/icons/context.png" width="44" alt=""> | **Built for automation** | JSON output, stable exit codes, API keys for CI, and exports verified by SHA-256. |

### Security and privacy

- Sign-in uses OAuth 2.1 with PKCE. Tokens and keys are kept in your system's keyring when there is one, otherwise in a file only you can read.
- Your memory lives in HyperMemory's hosted service, in [Germany](https://docs.hypermemory.io/features/account-and-data). To search it, the hooks send your prompt to the HyperMemory API.
- `hm setup` records what it writes, supports `--dry-run`, and leaves your other hooks and settings alone. `hm uninstall` reverses it.

## Learn more

| Page | What you find there |
|---|---|
| [Quickstart](https://docs.hypermemory.io/quickstart) | From nothing to a working memory |
| [CLI guide](https://docs.hypermemory.io/connect/cli) | Installing, updating and using `hm` |
| [Command reference](https://github.com/hypermemory-ai/hypermemory-cli/blob/main/docs/reference.md) | Every command, option and exit code |
| [What is a hypergraph?](https://docs.hypermemory.io/concepts/hypergraph) | The idea behind the memory |
| [How recall works](https://docs.hypermemory.io/concepts/recall) | From search to ranked results |
| [API reference](https://docs.hypermemory.io/api-reference/overview) | Build on the REST API |
| [Plans](https://docs.hypermemory.io/billing/plans) | Start free, with 6,000 queries and nodes |
| [hypermemory.io](https://hypermemory.io) | The website |

## Contributing

Found a bug or have an idea? [Open an issue](https://github.com/hypermemory-ai/hypermemory-cli/issues). Pull requests are welcome. This repository holds the CLI; the HyperMemory server is a separate hosted service.

```bash
git clone https://github.com/hypermemory-ai/hypermemory-cli.git && cd hypermemory-cli
uv sync --extra dev                              # or: pip install -e ".[dev]"
uv run hm --help                                 # run the CLI from source
uv run pytest cli_tests                          # mocked API; never touches your credentials
uvx ruff check . && uvx ruff format --check .
```

Tests that compare the CLI with the server's API contract are skipped unless `HM_MEMORY_CONTRACT` and `HM_ROUTE_OWNERSHIP` name the contract files, which only maintainers have.

## License

[Apache License 2.0](https://github.com/hypermemory-ai/hypermemory-cli/blob/main/LICENSE)

<p align="center"><sub>Built by the HyperMemory team.</sub></p>
