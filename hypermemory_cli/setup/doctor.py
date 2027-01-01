"""`hm doctor`: verify credentials, the REST API, the skill cache and the installed agent wiring."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from . import AGENTS, agents, api, claude_plugin, cloud, codex_hooks, codex_plugin, content, manifest, weekly_job
from . import skill as skill_cache
from .fileops import denies_server, has_block, hook_group_index, read_json_object, sha256_file
from .paths import Layout, SetupError, claude_dir, codex_home, git_root, layout

HTTP_TIMEOUT = 10.0
SELF_TEST_TIMEOUT = 30.0
STAGE_HOST = "stage.hypermemory.io"


@dataclass
class Check:
    name: str
    status: str  # pass | warn | fail | skip
    detail: str


def _shim_target(shim: Path) -> str:
    """What the shim will execute, resolved the same way the shim does."""
    if os.name == "nt" and shim.suffix == ".py":
        if not shim.is_file():
            raise SetupError(f"hook launcher is missing: {shim}")
        return sys.executable
    text = shim.read_text(encoding="utf-8")
    python = re.search(r"^BAKED_PY=(.+)$", text, re.M)
    package = re.search(r"^BAKED_PKG=(.+)$", text, re.M)
    if python and package:
        baked_py = python.group(1).strip().strip("'\"")
        baked_pkg = package.group(1).strip().strip("'\"")
        if Path(baked_py).is_file() and (Path(baked_pkg) / "__init__.py").is_file():
            return f"{baked_py} (baked hypermemory-cli at {baked_pkg})"
    on_path = shutil.which("hm")
    if on_path:
        return f"{on_path} (hm on PATH)"
    raise SetupError("neither the baked interpreter nor an hm on PATH exists")


def _hook_answer(shim: Path, event: str, agent: str, payload: dict[str, Any], key: str) -> str:
    """What the hook prints under `key` for this payload, run the way the agent runs it."""
    try:
        result = subprocess.run(
            [sys.executable if os.name == "nt" else "/bin/sh", str(shim), "hook", event, "--agent", agent],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=SELF_TEST_TIMEOUT,
            check=False,
        )
    except OSError as exc:
        raise SetupError(f"cannot start hook: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise SetupError(f"hook did not answer within {SELF_TEST_TIMEOUT:g}s") from exc
    if result.returncode != 0:
        raise SetupError(f"hook exited {result.returncode}: {result.stderr.strip()[:300]}")
    try:
        output = json.loads(result.stdout)
        return output["hookSpecificOutput"][key]
    except (ValueError, KeyError, TypeError) as exc:
        raise SetupError(
            f"hook printed no {event} {key}: {result.stderr.strip()[:300] or result.stdout[:300]}"
        ) from exc


def _hook_context(shim: Path, event: str, agent: str, payload: dict[str, Any]) -> str:
    """The context the hook gives the agent for this payload."""
    return _hook_answer(shim, event, agent, payload, "additionalContext")


def _self_test(shim: Path, agent: str) -> str:
    payload = {"session_id": "hm-doctor", "hook_event_name": "SessionStart", "source": "startup"}
    context_text = _hook_context(shim, "session-start", agent, payload)
    expected = "— mandatory, every turn" if agent == "claude" else "hypermemory-cli SKILL"
    if expected not in context_text:
        raise SetupError(f"hook ran without the HyperMemory rules: {context_text[:300]}")
    return f"SessionStart self-test returned {len(context_text)} characters of context"


# Prompts as Claude delivers them: a name, the prompt, and a pattern for the hook's answer. The person's
# words must be found inside a project's wrapper, and a finished background task must stay quiet.
_PROMPT_SAMPLES = (
    (
        "a project message",
        '<system-reminder id="1">note</system-reminder id="1">\n<wake reason="mention"><message trigger="true" '
        'trust="principal">HyperMemory self-test</message></wake>',
        r"HyperMemory recall( for this prompt|:)",  # a search was tried, whatever came of it
    ),
    ("a project notice", "<wake><system-note>note</system-note></wake>", "does not hold the person's own words"),
    (
        "a finished task",
        "<system-reminder>note</system-reminder>\n<task-notification>done</task-notification>",
        "no recall and no memory write are needed",
    ),
)


def _prompt_test(shim: Path) -> str:
    """Run the prompt hook on each sample. A session id with spaces is never recorded, so this leaves no trace."""
    for name, prompt, expected in _PROMPT_SAMPLES:
        context_text = _hook_context(
            shim, "user-prompt-submit", "claude", {"session_id": "hm doctor", "prompt": prompt}
        )
        if re.search(expected, context_text) is None:
            raise SetupError(f"the prompt hook did not understand {name}: {context_text[-300:]}")
    return f"the prompt hook understood {', '.join(name for name, _, _ in _PROMPT_SAMPLES)}"


def _codex_trust(hooks: dict[str, Any]) -> Check:
    """Whether Codex runs the hooks: only once the person approved them as they are now."""
    try:
        waiting = codex_hooks.not_approved(hooks)
    except SetupError as exc:
        return Check("codex hook trust", "warn", f"cannot tell whether the hooks are approved: {exc}")
    if waiting:
        return Check(
            "codex hook trust",
            "warn",
            f"Codex does not run these yet: {', '.join(waiting)}; approve the HyperMemory hooks in the ChatGPT app "
            "under Settings > Hooks, or with /hooks in codex",
        )
    return Check("codex hook trust", "pass", "Codex says the HyperMemory hooks are approved")


def _permission_check(label: str, data: dict[str, Any], path: Path) -> Check:
    """Whether the memory writer may run its hm commands without a permission prompt."""
    permissions = data.get("permissions")
    allowed = permissions.get("allow") if isinstance(permissions, dict) else None
    missing = [rule for rule in content.CLAUDE_ALLOW if rule not in (allowed or [])]
    if missing:
        detail = f"missing from permissions.allow in {path}: {', '.join(missing)}; rerun hm setup"
        return Check(f"{label} permissions", "fail", detail)
    return Check(f"{label} permissions", "pass", f"the hm memory commands are allowed in {path}")


def _rules_check(label: str, path: Path) -> Check:
    """Whether Codex may run the hm memory commands without asking."""
    if path.is_file() and path.read_text(encoding="utf-8") == content.codex_rules():
        return Check(f"{label} permissions", "pass", f"the hm memory commands are allowed in {path}")
    detail = f"{path} is missing or not from this version, so Codex may ask before every memory command; rerun hm setup"
    return Check(f"{label} permissions", "fail", detail)


def _path_check() -> Check:
    """Agents run the `hm` command by name in their shell."""
    found = shutil.which("hm")
    if found is None:
        fix = (
            "add the Python Scripts directory to PATH and open a new terminal"
            if os.name == "nt"
            else "open a new terminal, or run the installer again: curl -fsSL https://docs.hypermemory.io/install.sh | sh"
        )
        return Check("hm command", "fail", f"hm is not on your PATH; {fix}")
    return Check("hm command", "pass", found)


def _connector_check(label: str, data: dict[str, Any], entry: dict[str, Any], shim: Path) -> Check:
    """Whether a HyperMemory connector on the Claude account is kept away from Claude on this computer."""
    name = f"{label} connector"
    if os.environ.get("CLAUDE_CODE_REMOTE") == "true":
        return Check(name, "skip", "a cloud session uses HyperMemory's connector, so nothing is blocked here")
    url = cloud.connector_url()
    if entry["scope"] == "user" and not denies_server(data, url):
        return Check(name, "fail", f"{url} is not in deniedMcpServers of {entry['hooks']['path']}; rerun hm setup")
    payload = {"hook_event_name": "PreToolUse", "tool_name": "mcp__hypermemory__hm_recall"}
    answer = _hook_answer(shim, "pre-tool-use", "claude", payload, "permissionDecision")
    if answer != "deny":
        return Check(name, "fail", f"the hook did not refuse the connector's tools: {answer}")
    where = "on this computer" if entry["scope"] == "user" else "in this repository on your computers"
    return Check(name, "pass", f"HyperMemory's connector is blocked {where}, where hm does its job; not in the cloud")


def _hook_checks(label: str, entry: dict[str, Any], lay: Layout) -> list[Check]:
    agent = entry["agent"]
    checks: list[Check] = []
    hooks = entry.get("hooks")
    if hooks:
        data = read_json_object(Path(hooks["path"])) or {}
        # Against what this version installs, so a setup made by an older one is found too.
        missing = [
            event
            for event in content.HOOK_EVENTS[agent]
            if hook_group_index(data, event, lay.hook_command(content.EVENT_ARG[event])) is None
        ]
        if missing:
            checks.append(
                Check(f"{label} hooks", "fail", f"missing from {hooks['path']}: {', '.join(missing)}; rerun hm setup")
            )
        else:
            checks.append(
                Check(f"{label} hooks", "pass", f"{', '.join(hooks['commands'])} registered in {hooks['path']}")
            )
        if agent == "claude":
            checks.append(_permission_check(label, data, Path(hooks["path"])))
        try:
            target = _shim_target(lay.shim)
            checks.append(Check(f"{label} hook shim", "pass", f"{lay.shim} -> {target}"))
            checks.append(Check(f"{label} hook self-test", "pass", _self_test(lay.shim, agent)))
            if agent == "claude":
                checks.append(Check(f"{label} prompts", "pass", _prompt_test(lay.shim)))
                checks.append(_connector_check(label, data, entry, lay.shim))
        except (OSError, SetupError) as exc:
            checks.append(Check(f"{label} hook shim", "fail", f"{lay.shim}: {exc}"))
        if agent == "codex" and not missing:
            checks.append(_codex_trust(hooks))
    else:
        checks.append(
            Check(f"{label} hooks", "warn", "installed with --no-hooks; recall and write enforcement are off")
        )
    return checks


def _file_checks(label: str, entry: dict[str, Any], lay: Layout) -> list[Check]:
    checks: list[Check] = []
    for name, record in entry.get("files", {}).items():
        path = Path(name)
        if path == lay.shim:
            continue
        digest = sha256_file(path)
        if digest is None:
            checks.append(Check(f"{label} {path.name}", "fail", f"{path} is missing; rerun hm setup"))
        elif digest != record["sha256"]:
            checks.append(Check(f"{label} {path.name}", "warn", f"{path} changed after hm setup wrote it"))
        else:
            checks.append(Check(f"{label} {path.name}", "pass", str(path)))

    try:
        current = skill_cache.effective()
    except OSError:
        current = None  # reported by the "skill" check
    if (
        current is not None
        and lay.skill_file.exists()
        and lay.skill_file.read_text(encoding="utf-8") != current["content"]
    ):
        checks.append(
            Check(
                f"{label} skill version",
                "warn",
                f"{lay.skill_file} differs from the {current['source']} skill v{current['version']}; "
                f"rerun hm setup {entry['agent']}",
            )
        )

    block = entry.get("block")
    if block:
        path = Path(block["path"])
        present = path.exists() and has_block(path.read_text(encoding="utf-8"))
        checks.append(
            Check(
                f"{label} instructions",
                "pass" if present else "fail",
                f"HyperMemory block {'present' if present else 'missing'} in {path}",
            )
        )
    return checks


def _replaced_check(label: str, entry: dict[str, Any]) -> Check:
    """Whether the plugin or connector the CLI replaces is there as well."""
    agent = entry["agent"]
    module, title = (claude_plugin, "Claude") if agent == "claude" else (codex_plugin, "Codex")
    try:
        existing = module.find(entry["scope"], Path(entry["base"])).existing
    except (SetupError, OSError) as exc:
        return Check(f"{label} plugin", "warn", f"could not check for the HyperMemory plugin: {exc}")
    if existing:
        detail = "; ".join(item.describe() for item in existing)
        fix = f"`hm setup {agent}` removes it"
        return Check(f"{label} plugin", "warn", f"HyperMemory is in {title} twice: {detail}; {fix}")
    return Check(f"{label} plugin", "pass", "no HyperMemory plugin or MCP connector next to the CLI")


def _install_checks(entry: dict[str, Any]) -> list[Check]:
    agent, scope = entry["agent"], entry["scope"]
    module = agents.get(agent).implementation()
    if module is not None:
        return module.doctor_checks(entry)
    label = f"{agent} ({scope}{'' if scope == 'user' else ': ' + entry['base']})"
    try:
        lay = layout(agent, scope, Path(entry["base"]))
    except SetupError as exc:
        return [Check(label, "fail", str(exc))]
    checks = _hook_checks(label, entry, lay) + _file_checks(label, entry, lay)
    if lay.rules_file is not None:
        checks.append(_rules_check(label, lay.rules_file))
    checks.append(_replaced_check(label, entry))
    return checks


def _stage_candidates(cwd: Path) -> list[Path]:
    claude = claude_dir()
    candidates = [
        claude / "settings.json",
        claude / "settings.local.json",
        claude / ".claude.json" if claude != Path.home() / ".claude" else Path.home() / ".claude.json",
        codex_home() / "config.toml",
        codex_home() / "hooks.json",
    ]
    try:
        root = git_root(cwd)
    except SetupError:
        root = None
    if root is not None:
        candidates += [
            root / ".mcp.json",
            root / ".claude" / "settings.json",
            root / ".claude" / "settings.local.json",
            root / ".codex" / "config.toml",
            root / ".codex" / "hooks.json",
        ]
    return candidates


def _stage_check(cwd: Path) -> Check:
    hits = []
    for path in _stage_candidates(cwd):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        numbers = [str(i) for i, line in enumerate(lines, 1) if STAGE_HOST in line]
        if numbers:
            hits.append(f"{path}:{','.join(numbers[:5])}")
    if hits:
        return Check("staging URLs", "warn", f"{STAGE_HOST} is configured in: {'; '.join(hits)}")
    return Check("staging URLs", "pass", f"no {STAGE_HOST} in Claude Code or Codex config")


def _skill_in_use() -> str:
    try:
        current = skill_cache.effective()
    except OSError as exc:
        return f"the bundled skill could not be read: {exc}"
    return f"using the {current['source']} skill v{current['version']}"


def _cloud_check() -> Check:
    """Claude's cloud sessions, as far as this computer knows: it cannot see into the Claude account."""
    status = cloud.status()
    if status == cloud.DONE:
        return Check("claude cloud", "pass", "you set it up with `hm cloud setup` (hm cannot see your Claude account)")
    if status == cloud.OPENED:
        detail = "hm opened the page that sets it up; if you did not press Send there, run `hm cloud setup`"
        return Check("claude cloud", "skip", detail)
    return Check("claude cloud", "skip", "not set up; optional, `hm cloud setup` adds it")


def _weekly_checks() -> list[Check]:
    """Whether the Friday job is in the Claude app; nothing for somebody who did not say yes to it."""
    if not weekly_job.wanted():
        return []
    if weekly_job.is_missing():
        detail = f"the Friday job is not in the Claude app yet. {weekly_job.HOW_IT_GETS_THERE}"
        return [Check("weekly summary", "warn", detail)]
    return [Check("weekly summary", "pass", "the Friday job is in the Claude app")]


def run(cwd: Path) -> list[Check]:
    checks: list[Check] = [_path_check()]
    cfg, problem = api.load_credentials()
    if cfg is None:
        checks.append(Check("hm auth", "fail", problem))
    else:
        try:
            api.health(cfg, timeout=HTTP_TIMEOUT)
            checks.append(Check("api reachable", "pass", f"GET {cfg.api_url}/health ok"))
        except api.ApiError as exc:
            checks.append(Check("api reachable", "fail", str(exc)))
        try:
            data = api.overview(cfg, timeout=HTTP_TIMEOUT)
            nodes = data.get("total_nodes", data.get("node_count"))
            detail = f"authenticated call to {cfg.api_url} succeeded" + (
                f" ({nodes} nodes)" if nodes is not None else ""
            )
            checks.append(Check("hm auth", "pass", detail))
        except api.ApiError as exc:
            checks.append(Check("hm auth", "fail", str(exc)))
        try:
            _entry, outcome = skill_cache.refresh(cfg, timeout=HTTP_TIMEOUT)
            checks.append(Check("skill", "pass", outcome))
        except api.ApiError as exc:
            checks.append(Check("skill", "warn", f"server skill check failed: {exc}; {_skill_in_use()}"))
        except OSError as exc:
            checks.append(Check("skill", "fail", f"the bundled skill could not be read: {exc}"))

    data = manifest.load()
    for agent in AGENTS:
        installs = manifest.installs_for(data, agent)
        if not installs:
            checks.append(Check(agent, "skip", f"not set up (run `hm setup {agent}`)"))
            continue
        for entry in installs.values():
            checks.extend(_install_checks(entry))
    if cloud.claude_is_set_up():
        checks.append(_cloud_check())
    checks += _weekly_checks()
    checks.append(_stage_check(cwd))
    return checks


def as_json(checks: list[Check]) -> str:
    return json.dumps(
        {"ok": not any(c.status == "fail" for c in checks), "checks": [asdict(c) for c in checks]}, indent=2
    )
