"""HyperMemory in Claude's cloud sessions: what goes into the person's Claude account, and whether it did.

A cloud session starts on an empty machine without the files `hm setup` wrote here. Two things in the Claude
account bring HyperMemory there: a connector, signed in with OAuth, which gives Claude the memory tools, and a few
lines in the setup script of the cloud environment, which install the hooks. Claude lets no program on this computer
change either. A cloud session can propose the change to its own environment, though, and the person approves it on a
card. So `hm cloud setup` opens a new cloud session with that request filled in.
"""

from __future__ import annotations

import json
import shlex
from importlib import resources
from pathlib import Path
from urllib.parse import quote

from .. import config
from . import manifest
from .fileops import atomic_write, read_json_object
from .paths import hm_config_dir

CONNECTOR_NAME = "HyperMemory"
CONNECTORS_PAGE = "https://claude.ai/customize/connectors"
# Fills in a new cloud session: https://code.claude.com/docs/en/web-quickstart#pre-fill-sessions
SESSION_PAGE = "https://claude.ai/code"
ENVIRONMENT = "Default"  # the one every account starts with

DONE = "done"  # set up by hand, with the script of 2.3.14
OPENED = "opened"  # the filled-in session was opened; hm cannot see what the person did there
SKIPPED = "skipped"  # said no to 2.3.14's question

# The first release that brings the hooks as a file of their own, and never a next major one.
PACKAGE = "hypermemory-cli>=2.3.15,<3"

# What Claude's environment tool takes for a setup script; it refuses anything longer, so no card would appear.
MOST_LINES, MOST_BYTES_A_LINE = 100, 200

# Only wheels, without dependencies: nothing but this package is trusted, and none of its code runs before all of
# it is there. -U also replaces what a failed first try left. $a is split into words on purpose.
_INSTALL = (
    f'd=$(mktemp -d); a="install -qU --no-deps --only-binary :all: --target $d {PACKAGE}"\n'
    "{ uv pip $a || python3 -m pip $a; } && "
    "python3 -I $d/hypermemory_cli/data/hypermemory_cloud.py install"
)


def _hooks() -> str:
    """The program that holds the hooks, the rules and their installation."""
    return (resources.files("hypermemory_cli") / "data" / "hypermemory_cloud.py").read_text(encoding="utf-8")


def script() -> str:
    """A setup script that carries the hooks itself and uses no network. It holds no secret.

    The comments of the hooks file stay out, which keeps the script within MOST_LINES.
    """
    hooks = "".join(line for line in _hooks().splitlines(keepends=True) if not line.startswith("#"))
    return (
        "#!/bin/bash\n"
        "# HyperMemory for Claude's cloud sessions, from `hm cloud setup --print`. It holds no key and downloads "
        "nothing.\n"
        "mkdir -p \"$HOME/.claude\" && cat > \"$HOME/.claude/hypermemory-cloud.py\" <<'PY'\n"
        f"{hooks}PY\n"
        'python3 "$HOME/.claude/hypermemory-cloud.py" install || echo "HyperMemory was not set up: see the error '
        'above."; exit 0\n'
    )


def setup_lines() -> str:
    """The lines for the setup script of a cloud environment. They always succeed, so sessions start.

    When the install fails they leave a note for Claude. Its markers are those of the rules, so an install that
    works replaces it.
    """
    return (
        "# HyperMemory: memory hooks for Claude, from https://pypi.org/project/hypermemory-cli\n"
        f"hm={shlex.quote(_INSTALL)}\n"
        'bash -c "$hm" || { mkdir -p ~/.claude; grep -qs hypermemory-cloud ~/.claude/CLAUDE.md || printf '
        "'%s\\n' '' \\\n"
        "  '<!-- hypermemory-cloud -->' 'HyperMemory could not be installed on this machine.' \\\n"
        "  'Tell the person that before anything else, then try again with this command:' \"$hm\" \\\n"
        "  '<!-- /hypermemory-cloud -->' >> ~/.claude/CLAUDE.md; } || true\n"
    )


def request() -> str:
    """What the person sends to Claude in a cloud session, which then proposes the change for them to approve."""
    return (
        "Set up HyperMemory in this cloud environment. This needs no repository.\n\n"
        "1. Add these lines to the environment's setup script, above any exit line, and keep everything else that is "
        "there. If an older HyperMemory block is there (it writes hypermemory-cloud.py), replace that block:\n\n"
        f"```bash\n{setup_lines()}```\n\n"
        "Propose the change with your environment tool, so I only have to approve it.\n\n"
        "2. Then check whether you have a tool whose name ends in hm_recall. If you do not, ask me to open "
        f"{CONNECTORS_PAGE}, add a custom connector named {CONNECTOR_NAME} with the address {connector_url()}, and "
        "connect it.\n\n"
        "Change nothing else."
    )


def session_link() -> str:
    """The page of a new cloud session with that request filled in; the person only has to send it."""
    return f"{SESSION_PAGE}?environment={quote(ENVIRONMENT, safe='')}&prompt={quote(request(), safe='')}"


def connector_url() -> str:
    """The address of the HyperMemory server this hm uses, as a Claude connector takes it."""
    return config.resolve_api_url().rstrip("/") + "/mcp"


def _state_file() -> Path:
    return hm_config_dir() / "cloud-setup.json"


def remember(answer: str) -> None:
    """Keep what was done, so that an install or update does not start it again."""
    atomic_write(_state_file(), json.dumps({"answer": answer}, indent=2) + "\n")


def status() -> str | None:
    """DONE, OPENED or SKIPPED; None when it never came up. An older script keeps working, so it counts as DONE."""
    answer = (read_json_object(_state_file()) or {}).get("answer")
    return answer if answer in (DONE, OPENED, SKIPPED) else None


def claude_is_set_up() -> bool:
    """Whether `hm setup` put HyperMemory into Claude for all projects of this person."""
    return any(
        entry.get("agent") == "claude" and entry.get("scope") == "user"
        for entry in manifest.load()["installs"].values()
    )
