"""Shared fixtures for the hm setup / doctor / hook tests.

Every test runs against a temporary HOME, CLAUDE_CONFIG_DIR, CODEX_HOME, HERMES_HOME,
KIMI_CODE_HOME, OPENCLAW_STATE_DIR and hm config dir, with fake `claude` and `codex`
executables first on PATH that record any call, and no real agent executable on PATH.
A session guard asserts the real agent config files are untouched.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx

from hypermemory_cli import config


def _bundled_skill_version() -> str:
    """The version in the front matter of the skill bundled in the package."""
    from hypermemory_cli.setup import skill

    return skill.bundled()["version"]


API = "https://api.hm-test.invalid"
# What the mock server's `cli` skill variant serves. By default it has the same
# version as the skill bundled in the package but older text, like a server
# deployed before this CLI release: setup and the hooks must keep the bundled skill.
# The version is read from the bundled skill, so a skill release never edits tests.
SKILL_VERSION = _bundled_skill_version()
SKILL_CONTENT = (
    f"---\nname: hypermemory-cli\nversion: {SKILL_VERSION}\n---\n\n# HyperMemory CLI (server copy)\n\n"
    "Run `hm` via shell. Output is JSON on stdout.\n"
)
# A server that has a newer skill than the bundled one (see the newer_server_skill fixture).
NEWER_SKILL_VERSION = f"{int(SKILL_VERSION.split('.')[0]) + 1}.0.0"
NEWER_SKILL_CONTENT = (
    f"---\nname: hypermemory-cli\nversion: {NEWER_SKILL_VERSION}\n---\n\n# HyperMemory CLI (newer server copy)\n\n"
    "Run `hm` via shell. Output is JSON on stdout.\n"
)
SERVER_SKILL = {"version": SKILL_VERSION, "content": SKILL_CONTENT}

GRAFT_CLAUDE_SETTINGS = {
    "permissions": {"allow": ["Bash(git status)"]},
    "hooks": {
        "SessionStart": [
            {"hooks": [{"type": "command", "command": 'node "/x/graft-hooks.cjs" session-start', "timeout": 8000}]}
        ],
        "UserPromptSubmit": [
            {"hooks": [{"type": "command", "command": 'node "/x/graft-hooks.cjs" prompt', "timeout": 15000}]}
        ],
        "PostToolUse": [
            {
                "matcher": "Write|Edit|MultiEdit",
                "hooks": [{"type": "command", "command": 'node "/x/graft-hooks.cjs" post-edit', "timeout": 10000}],
            }
        ],
        "Stop": [{"hooks": [{"type": "command", "command": 'node "/x/graft-hooks.cjs" stop', "timeout": 8000}]}],
    },
    "statusLine": {"type": "command", "command": "graft statusline"},
}

GRAFT_CODEX_HOOKS = {
    "hooks": {
        "SessionStart": [
            {
                "matcher": "startup|resume|compact",
                "hooks": [{"type": "command", "command": 'node "/x/graft-hooks.cjs" session-start', "timeout": 10000}],
            }
        ],
        "Stop": [{"hooks": [{"type": "command", "command": 'node "/x/graft-hooks.cjs" stop', "timeout": 10000}]}],
    }
}

_REAL_FILES = [
    Path.home() / ".claude" / "settings.json",
    Path.home() / ".claude" / "CLAUDE.md",
    Path.home() / ".codex" / "hooks.json",
    Path.home() / ".codex" / "config.toml",
    Path.home() / ".codex" / "AGENTS.md",
    Path.home() / ".kimi-code" / "config.toml",
    Path.home() / ".kimi-code" / "AGENTS.md",
    Path.home() / ".config" / "hypermemory" / "config.json",
    Path.home() / ".openclaw" / "openclaw.json",
    Path.home() / ".hermes" / "config.yaml",
]

# The executables `hm setup all` detects agents by (setup/agents.py).
AGENT_BINARIES = ("claude", "codex", "hermes", "kimi", "openclaw")


def isolated_path(bin_dir: Path) -> str:
    """bin_dir, then the real PATH without directories holding a real agent executable.

    `hm setup all` detects agents by their command on PATH, so a real `hermes` or `claude`
    on the developer's machine must not count: only the fakes in bin_dir do.
    """
    kept = [
        entry
        for entry in os.environ["PATH"].split(os.pathsep)
        if entry and not any(os.access(Path(entry) / name, os.X_OK) for name in AGENT_BINARIES)
    ]
    return os.pathsep.join([str(bin_dir), *kept])


def _digest(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


@pytest.fixture(scope="session", autouse=True)
def real_config_untouched():
    before = {path: _digest(path) for path in _REAL_FILES}
    yield
    after = {path: _digest(path) for path in _REAL_FILES}
    assert before == after, "a test modified the real user's agent config"


def _fake_agent(bin_dir: Path, name: str, log: Path) -> None:
    script = bin_dir / name
    # `claude plugin list --json` answers that no plugin is installed.
    answer = 'case "$*" in "plugin list --json") echo "[]";; esac\n' if name == "claude" else ""
    script.write_text(f'#!/bin/sh\necho "{name} $*" >> "{log}"\n{answer}exit 0\n')
    script.chmod(script.stat().st_mode | stat.S_IXUSR)


_CODEX_WITH_HOOKS = """\
#!{python}
# Answers like `codex app-server`: a hook is trusted while it is exactly what was approved.
import json, pathlib, sys

home = pathlib.Path({home!r})
for line in sys.stdin:
    message = json.loads(line)
    if message["method"] == "initialize":
        print(json.dumps({{"id": message["id"], "result": {{}}}}), flush=True)
    if message["method"] == "hooks/list":
        approved = json.loads((home / "approved.json").read_text())
        hooks = [
            dict(handler, eventName=event[0].lower() + event[1:], enabled=True,
                 trustStatus="trusted" if handler in approved else "modified")
            for event, groups in json.loads((home / "hooks.json").read_text())["hooks"].items()
            for group in groups
            for handler in group["hooks"]
        ]
        print(json.dumps({{"method": "some/notification"}}), flush=True)
        print(json.dumps({{"id": message["id"], "result": {{"data": [{{"hooks": hooks}}]}}}}), flush=True)
"""


def approve_codex_hooks(env) -> None:
    """Approve the hooks as they are now, and put a Codex on PATH that knows about it."""
    groups = json.loads((env.codex / "hooks.json").read_text())["hooks"].values()
    approved = [handler for event in groups for group in event for handler in group["hooks"]]
    (env.codex / "approved.json").write_text(json.dumps(approved))
    script = env.tmp / "bin" / "codex"
    script.write_text(_CODEX_WITH_HOOKS.format(python=sys.executable, home=str(env.codex)))


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    argv_log = tmp_path / "agent-argv.log"
    _fake_agent(bin_dir, "claude", argv_log)
    _fake_agent(bin_dir, "codex", argv_log)
    _fake_agent(bin_dir, "hm", argv_log)  # setup refuses when agents could not run `hm`
    hm_dir = home / ".config" / "hypermemory"
    monkeypatch.setenv("HOME", str(home))
    if os.name == "nt":
        monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    monkeypatch.setenv("HERMES_HOME", str(home / ".hermes"))
    monkeypatch.setenv("KIMI_CODE_HOME", str(home / ".kimi-code"))
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(home / ".openclaw"))
    for name in ("OPENCLAW_HOME", "OPENCLAW_CONFIG_PATH", "OPENCLAW_WORKSPACE_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HYPERMEMORY_API_KEY", "hm_test_key_1234")
    monkeypatch.setenv("HYPERMEMORY_API_URL", API)
    monkeypatch.setenv("PATH", isolated_path(bin_dir))
    monkeypatch.setattr(config, "CONFIG_DIR", hm_dir)
    monkeypatch.setattr(config, "CONFIG_FILE", hm_dir / "config.json")
    monkeypatch.chdir(tmp_path)
    return SimpleNamespace(
        tmp=tmp_path,
        home=home,
        claude=home / ".claude",
        codex=home / ".codex",
        hermes=home / ".hermes",
        kimi=home / ".kimi-code",
        openclaw=home / ".openclaw",
        hm_dir=hm_dir,
        argv_log=argv_log,
    )


def skills_handler(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    version = SERVER_SKILL["version"]
    skill = {"name": "hypermemory-cli", "variant": "cli", "version": version, "content": SERVER_SKILL["content"]}
    if body["action"] == "get":
        assert body["variant"] == "cli" and body["include_content"] is True
        return httpx.Response(200, json={"catalog_version": version, "skill": skill})
    return httpx.Response(400, json={"detail": "bad action"})


@pytest.fixture
def api_mock():
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{API}/api/v1/memory/skills").mock(side_effect=skills_handler)
        # SessionStart reads the caller's organizations from the overview; a user in none by default.
        mock.get(f"{API}/api/v1/memory/overview").mock(return_value=httpx.Response(200, json={"total_nodes": 0}))
        yield mock


@pytest.fixture
def newer_server_skill(monkeypatch):
    """Make the mock server serve a skill newer than the bundled one."""
    monkeypatch.setitem(SERVER_SKILL, "version", NEWER_SKILL_VERSION)
    monkeypatch.setitem(SERVER_SKILL, "content", NEWER_SKILL_CONTENT)


def git_init(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    return path.resolve()


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))
