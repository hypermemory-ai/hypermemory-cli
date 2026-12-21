"""Every `hm` command and flag that setup installs or the hooks inject must exist in this CLI.

The skill, the CLAUDE.md / AGENTS.md block, the memory-writer agent and the hook
context are instructions an agent executes literally; a command or flag that the
CLI does not have turns into a failed shell call on every turn. This test installs
for both agents, runs every hook path, extracts each `hm ...` invocation from the
code in that text, and checks it against the Typer app.
"""

# ruff: noqa: F811  (pytest fixtures are imported from setup_env)

from __future__ import annotations

import json
import re
import shlex
from pathlib import Path

import httpx
import typer
from typer.testing import CliRunner

from hypermemory_cli.commands import app as typer_app
from hypermemory_cli.main import app
from hypermemory_cli.setup import content, installer, kimi, openclaw, skill
from hypermemory_cli.setup.paths import layout

from .hermes_env import install_fake_hermes
from .setup_env import (  # noqa: F401  (fixtures)
    API,
    api_mock,
    env,
    git_init,
    real_config_untouched,
)

runner = CliRunner()
GLOBAL_FLAGS = {"--json", "--help"}

# ── Command table from the Typer app ─────────────────────────────────────────


def _options(command) -> set[str]:
    names = set(GLOBAL_FLAGS)
    for param in command.params:
        if param.param_type_name == "option":
            names.update(param.opts)
            names.update(param.secondary_opts)
    return names


def command_table() -> dict[tuple[str, ...], set[str]]:
    """(subcommand path) -> accepted option names, for every command and group."""
    root = typer.main.get_command(typer_app)
    table: dict[tuple[str, ...], set[str]] = {}

    def walk(group, prefix: tuple[str, ...]) -> None:
        for name, sub in group.commands.items():
            path = (*prefix, name)
            table[path] = _options(sub)
            if hasattr(sub, "commands"):
                walk(sub, path)

    walk(root, ())
    return table


# ── Extracting hm invocations from Markdown / prose ──────────────────────────

_FENCE = re.compile(r"```[^\n]*\n(.*?)```", re.S)
_SPAN = re.compile(r"`([^`\n]+)`")
_HM = re.compile(r"(?<![\w$/.-])hm\s+(?=\S)")
# Where one shell command ends: an unescaped pipe, &&, ;, a newline, a comment, or a closing paren.
_COMMAND_END = re.compile(r"(?<!\\)\||&&|;|\n|\s#|\)")


def _without_wrong_examples(text: str) -> str:
    """Blank the first column of Markdown tables headed "Wrong" (the skill's naming-trap table)."""
    lines = []
    in_wrong_table = False
    for line in text.splitlines():
        cells = line.split("|")
        if not line.lstrip().startswith("|"):
            in_wrong_table = False
        elif not in_wrong_table and len(cells) > 2 and cells[1].strip() == "Wrong":
            in_wrong_table = True
        elif in_wrong_table and len(cells) > 2:
            line = "|".join([cells[0], " ", *cells[2:]])
        lines.append(line)
    return "\n".join(lines)


def code_segments(text: str) -> list[str]:
    """Fenced code blocks (with backslash continuations joined) and inline code spans."""
    text = _without_wrong_examples(text)
    segments = [block.replace("\\\n", " ") for block in _FENCE.findall(text)]
    segments += _SPAN.findall(_FENCE.sub("", text))
    return segments


def _tokens(command: str) -> list[str]:
    try:
        return shlex.split(command)
    except ValueError:  # an unterminated quote in a multi-line JSON example
        return command.split()


def invocations(text: str) -> list[list[str]]:
    """Token lists, each starting after `hm`, for every hm invocation in the text's code."""
    found = []
    for segment in code_segments(text):
        for match in _HM.finditer(segment):
            rest = segment[match.end() :]
            end = _COMMAND_END.search(rest)
            found.append(_tokens(rest[: end.start()] if end else rest))
    return found


def _flag_name(token: str) -> str | None:
    token = token.strip("[]{}(),")
    if not token.startswith("-") or token in ("-", "--") or token[1:2].isdigit():
        return None
    return token.split("=", 1)[0]


def problems(tokens: list[str], table: dict[tuple[str, ...], set[str]]) -> list[str]:
    """What in one `hm ...` invocation does not exist in the CLI."""
    words = [t for t in tokens if t not in GLOBAL_FLAGS]
    if not words or not re.fullmatch(r"[a-z][a-z_-]*", words[0]):
        return []  # "the `hm` command", "`hm` via shell": a mention, not an invocation
    path: tuple[str, ...] = (words[0],)
    if path not in table:
        return [f"hm {words[0]}: no such command"]
    rest = words[1:]
    subgroup = {key[1] for key in table if len(key) == 2 and key[0] == path[0]}
    if subgroup:
        if not rest:
            return []
        choices = re.split(r"\\?\|", rest[0])  # a Markdown table cell listing alternatives: outline\|range
        missing = [choice for choice in choices if choice not in subgroup]
        if missing:
            return [f"hm {path[0]} {m}: no such subcommand" for m in missing]
        rest = rest[1:]
        paths = [(path[0], choice) for choice in choices]
    else:
        paths = [path]
    issues = []
    for flag in filter(None, (_flag_name(t) for t in rest)):
        issues.extend(f"hm {' '.join(p)} {flag}: no such option" for p in paths if flag not in table[p])
    return issues


# ── The text setup installs and the hooks inject ─────────────────────────────


def _hook_context(event: str, agent: str, payload: dict) -> str:
    result = runner.invoke(app, ["hook", event, "--agent", agent], input=json.dumps(payload))
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    specific = data.get("hookSpecificOutput", {})
    return (
        specific.get("additionalContext")
        or specific.get("permissionDecisionReason")  # Kimi's Stop block
        or data.get("message")  # Kimi's UserPromptSubmit context
        or data.get("reason", "")
    )


def _claude_stop_reasons(tmp: Path) -> list[str]:
    user = {"type": "user", "uuid": "u1", "message": {"role": "user", "content": "Fix the deploy script"}}
    text = {"type": "text", "text": "Done."}
    dispatch = {"type": "tool_use", "name": "Agent", "input": {"subagent_type": "hypermemory-memory-writer"}}
    reasons = []
    for parts in ([text], [text, dispatch]):
        path = tmp / "claude-stop.jsonl"
        path.write_text("\n".join(json.dumps(e) for e in [user, {"type": "assistant", "message": {"content": parts}}]))
        reasons.append(_hook_context("stop", "claude", {"session_id": "refs", "transcript_path": str(path)}))
    return reasons


def _codex_stop_reason(tmp: Path) -> str:
    path = tmp / "codex-stop.jsonl"
    path.write_text(json.dumps({"type": "turn_context", "payload": {"turn_id": "t1"}}) + "\n")
    return _hook_context("stop", "codex", {"session_id": "refs", "turn_id": "t1", "transcript_path": str(path)})


def installed_texts(env, api_mock, monkeypatch) -> dict[str, str]:
    texts: dict[str, str] = {}
    installer.install("claude", "user", cwd=env.tmp)
    installer.install("codex", "user", cwd=env.tmp)
    repo = git_init(env.tmp / "repo")
    installer.install("codex", "project", cwd=repo)
    installer.install("kimi", "user", cwd=env.tmp)
    installer.install("kimi", "project", cwd=repo)
    targets = (("claude", "user", env.tmp), ("codex", "user", env.tmp), ("codex", "project", repo))
    layouts = [layout(agent, scope, cwd) for agent, scope, cwd in targets]
    layouts += [kimi.layout("user", env.tmp), kimi.layout("project", repo)]
    for lay in layouts:
        for path in (lay.skill_file, lay.instructions_file, lay.writer_agent_file):
            if path is not None:
                texts[str(path)] = path.read_text(encoding="utf-8")
    hermes_home = install_fake_hermes(env, monkeypatch).home
    installer.install("hermes", "user", cwd=env.tmp)
    hermes_files = [p for p in sorted(hermes_home.rglob("*")) if p.suffix in (".py", ".md", ".yaml")]
    assert len(hermes_files) >= 4  # plugin __init__.py, cli.py, plugin.yaml, SKILL.md (and config.yaml)
    texts.update({str(path): path.read_text(encoding="utf-8") for path in hermes_files})
    # OpenClaw: the plugin's per-turn protocol, the workspace AGENTS.md block and the skill.
    (env.openclaw / "workspace").mkdir(parents=True, exist_ok=True)
    (env.openclaw / "workspace" / "AGENTS.md").write_text("# AGENTS.md\n", encoding="utf-8")
    openclaw.install("user", cwd=env.tmp)
    oc_layout, oc_plugin = openclaw.layout("user", env.tmp)
    for path in (oc_layout.skill_file, oc_layout.instructions_file, oc_plugin / "protocol.md"):
        texts[str(path)] = path.read_text(encoding="utf-8")
    texts["bundled skill"] = skill.bundled()["content"]
    texts["claude block"] = content.claude_block()
    texts["codex block"] = content.codex_block()
    texts["writer agent"] = content.writer_agent()
    texts["kimi block"] = kimi.instructions_block()

    api_mock.post(f"{API}/api/v1/memory/recall").mock(
        return_value=httpx.Response(200, json={"results": [{"key": "k", "node_type": "fact", "description": "d"}]})
    )
    orgs = [{"organization_id": "org_a", "name": "Acme"}, {"organization_id": "org_b", "name": "Beta"}]
    api_mock.get(f"{API}/api/v1/memory/overview").mock(
        return_value=httpx.Response(200, json={"total_nodes": 1, "organizations": orgs})
    )
    for agent in ("claude", "codex"):
        texts[f"{agent} session-start"] = _hook_context("session-start", agent, {"session_id": "refs"})
        assert "`hm org use org_b`" in texts[f"{agent} session-start"]
        for prompt in ("How do we deploy the API?", "thanks"):
            payload = {"session_id": "refs", "turn_id": "t1", "prompt": prompt, "model": "m"}
            texts[f"{agent} prompt {prompt!r}"] = _hook_context("user-prompt-submit", agent, payload)
    for organization_memory in (
        {"status": "selection_required", "organizations": orgs},
        {"status": "failed", "organizations": orgs, "error": "org search timed out"},
        {
            "status": "included",
            "organizations": orgs,
            "organization_id": "org_a",
            "name": "Acme",
            "graph_id": "g_a",
            "count": 1,
            "results": [{"key": "fact_org", "node_type": "fact", "description": "shared"}],
            "_search_meta": {},
        },
    ):
        api_mock.post(f"{API}/api/v1/memory/recall").mock(
            return_value=httpx.Response(200, json={"results": [], "organization_memory": organization_memory})
        )
        payload = {"session_id": "refs", "turn_id": "t1", "prompt": "How do we deploy the API?", "model": "m"}
        texts[f"org {organization_memory['status']}"] = _hook_context("user-prompt-submit", "claude", payload)
    for prompt in ("thanks", "How do we deploy the API?"):  # the substantive turn is the one Stop checks
        payload = {"session_id": "refs_kimi", "cwd": str(env.tmp), "prompt": [{"type": "text", "text": prompt}]}
        texts[f"kimi prompt {prompt!r}"] = _hook_context("user-prompt-submit", "kimi", payload)
    texts["kimi stop"] = _hook_context("stop", "kimi", {"session_id": "refs_kimi", "cwd": str(env.tmp)})
    api_mock.post(f"{API}/api/v1/memory/recall").mock(side_effect=httpx.ConnectError("down"))
    texts["recall failure"] = _hook_context("user-prompt-submit", "codex", {"session_id": "refs", "prompt": "Deploy?"})
    monkeypatch.delenv("HYPERMEMORY_API_KEY")
    texts["not logged in"] = _hook_context("user-prompt-submit", "claude", {"session_id": "refs", "prompt": "Deploy?"})
    for index, reason in enumerate(_claude_stop_reasons(env.tmp)):
        texts[f"claude stop {index}"] = reason
    texts["codex stop"] = _codex_stop_reason(env.tmp)
    return texts


# ── Tests ────────────────────────────────────────────────────────────────────


def test_extractor_finds_commands_flags_and_subcommands():
    table = command_table()
    text = (
        'Run `hm --json recall "q" --max-results 5` then\n'
        "```bash\nhm store k \"d\" --type fact \\\n  --rels '[]'\necho x | hm login --api-key\n"
        'hm --json orphans --limit 20\n# enriched -> hm relate --from A --to B --rel "why"\n```\n'
        "| `hm tabular outline\\|range FILE_ID` | `hm skill get [--variant V \\| --name N]` |\n"
        "the `hm` command; `hm export -o f.json --no-wait`\n\n"
        "| Wrong | Correct |\n|---|---|\n| `hm related KEY` | `hm find KEY` |\n"
    )
    found = invocations(text)
    assert ["recall", "q", "--max-results", "5"] in [[t for t in f if t != "--json"] for f in found]
    assert any(f[:2] == ["relate", "--from"] for f in found)
    assert all(problems(f, table) == [] for f in found), [problems(f, table) for f in found]
    bad = invocations("`hm export --pattern x` `hm related KEY` `hm tabular sheets F` `hm recall q --limit 3`")
    assert [problems(f, table) for f in bad] == [
        ["hm export --pattern: no such option"],
        ["hm related: no such command"],
        ["hm tabular sheets: no such subcommand"],
        ["hm recall --limit: no such option"],
    ]


def test_every_installed_and_injected_hm_command_exists(env, api_mock, monkeypatch):
    table = command_table()
    texts = installed_texts(env, api_mock, monkeypatch)
    issues = {}
    total = 0
    for name, text in texts.items():
        found = [p for tokens in invocations(text) for p in problems(tokens, table)]
        total += len(invocations(text))
        if found:
            issues[name] = sorted(set(found))
    assert not issues, json.dumps(issues, indent=2)
    assert total > 100  # the extractor really saw the skill, the blocks, the writer and the hooks
    assert "BLOCKED by the HyperMemory Stop hook" in texts["kimi stop"]  # the Kimi texts were really collected
    assert "hypermemory-cli SKILL" in texts["kimi prompt 'How do we deploy the API?'"]
    commands = {tokens[0] for text in texts.values() for tokens in invocations(text) if tokens}
    for expected in ("recall", "store", "update", "relate", "timeline-write", "hm_tokens", "tabular", "ready"):
        assert expected in commands, expected
