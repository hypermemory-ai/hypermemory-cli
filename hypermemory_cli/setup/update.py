"""`hm install --update`: runs the current installer for the agents that are already set up.

The installer does all the work (a new hm, older copies, the terminal, sign-in, agents, checks), so an
update and an install can never drift apart. This module only fetches it and hands over to it.
"""

from __future__ import annotations

import os
import shutil
import sys

import httpx

from . import AGENTS, manifest
from .paths import SetupError

INSTALLER = "https://docs.hypermemory.io/install.sh"
TIMEOUT = 30
# The installer's first and last line. A sign-in page of a network or half a download has not got both.
FIRST_LINE = "#!/bin/sh"
LAST_LINE = 'main "$@"'


def arguments() -> list[str]:
    """What the installer is asked to do: refresh the agents set up for this user, and never add one."""
    recorded = {entry.get("agent") for entry in manifest.load()["installs"].values() if entry.get("scope") == "user"}
    return [name for name in AGENTS if name in recorded] or ["--hm-only"]


def fetch() -> str:
    """The current installer."""
    try:
        response = httpx.get(INSTALLER, timeout=TIMEOUT)
    except httpx.HTTPError as exc:
        raise SetupError(f"the update could not be downloaded from {INSTALLER}: {exc}") from exc
    if response.status_code != 200:
        raise SetupError(f"the update could not be downloaded: {INSTALLER} answered {response.status_code}")
    lines = response.text.strip().splitlines()
    if not lines or lines[0] != FIRST_LINE or lines[-1] != LAST_LINE:
        raise SetupError(f"{INSTALLER} did not answer with the installer. Check this computer's network connection")
    return response.text


def run(script: str, args: list[str]) -> None:
    """Become the installer. This process ends here, so the hm being replaced is not running any more."""
    shell = shutil.which("sh")
    if os.name == "nt" or shell is None:
        raise SetupError("updating needs macOS or Linux. On Windows, run this inside WSL")
    sys.stdout.flush()
    sys.stderr.flush()
    os.execv(shell, [shell, "-c", script, "install.sh", *args])
