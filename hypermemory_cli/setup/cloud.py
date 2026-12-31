"""HyperMemory in Claude's cloud sessions: what goes into the person's Claude account, and whether it did.

A cloud session starts on an empty machine without the files `hm setup` wrote here. Two things in the Claude
account bring HyperMemory there: a connector, signed in with OAuth, which gives Claude the memory tools, and a
setup script, whose hooks hold Claude to a recall before other tools and a save before the turn ends. No program
may change either, so the person does it once; `hm cloud setup` opens the pages and puts the text on the clipboard.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from importlib import resources

from .. import config
from . import manifest
from .fileops import atomic_write, read_json_object
from .paths import hm_config_dir

CONNECTOR_NAME = "HyperMemory"
CONNECTORS_PAGE = "https://claude.ai/customize/connectors"
ENVIRONMENTS_PAGE = "https://claude.ai/code"

DONE = "done"
SKIPPED = "skipped"
CHANGED = "changed"  # done with the script of an older hm

# The first of these programs that exists takes the text on its stdin.
_CLIPBOARDS = {
    "darwin": (("pbcopy",),),
    "win32": (("clip",),),
}
_LINUX_CLIPBOARDS = (("wl-copy",), ("xclip", "-selection", "clipboard"), ("xsel", "--clipboard", "--input"))


def script() -> str:
    """The setup script for a Claude cloud environment. It holds no secret."""
    return (resources.files("hypermemory_cli") / "data" / "claude-cloud-setup.sh").read_text(encoding="utf-8")


def connector_url() -> str:
    """The address of the HyperMemory server this hm uses, as a Claude connector takes it."""
    return config.resolve_api_url().rstrip("/") + "/mcp"


def copy(text: str) -> bool:
    """Put the text on the clipboard; False when this computer has no program for that."""
    for command in _CLIPBOARDS.get(sys.platform, _LINUX_CLIPBOARDS):
        if shutil.which(command[0]) is None:
            continue
        try:
            # Output is dropped: xclip and wl-copy stay behind to serve the text, and would hold a pipe open.
            subprocess.run(
                list(command),
                input=text.encode("utf-8"),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=True,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        return True
    return False


def _state_file():
    return hm_config_dir() / "cloud-setup.json"


def _digest() -> str:
    return hashlib.sha256(script().encode("utf-8")).hexdigest()


def remember(answer: str) -> None:
    """Keep what the person did, so that an update does not ask again. Which script it was tells when it changed."""
    atomic_write(_state_file(), json.dumps({"answer": answer, "script": _digest()}, indent=2) + "\n")


def forget() -> bool:
    """Drop that note; True when the person had set the cloud up."""
    was_done = status() in (DONE, CHANGED)
    _state_file().unlink(missing_ok=True)
    return was_done


def status() -> str | None:
    """DONE, CHANGED or SKIPPED; None when the person was never asked."""
    state = read_json_object(_state_file()) or {}
    if state.get("answer") != DONE:
        return SKIPPED if state.get("answer") == SKIPPED else None
    return DONE if state.get("script") == _digest() else CHANGED


def claude_is_set_up() -> bool:
    """Whether `hm setup` put HyperMemory into Claude for all projects of this person."""
    return any(
        entry.get("agent") == "claude" and entry.get("scope") == "user"
        for entry in manifest.load()["installs"].values()
    )
