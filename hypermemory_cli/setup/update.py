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
PYPI_METADATA = "https://pypi.org/pypi/hypermemory-cli/json"
TIMEOUT = 30
# The installer's first and last line. A sign-in page of a network or half a download has not got both.
FIRST_LINE = "#!/bin/sh"
LAST_LINE = 'main "$@"'


def pypi_latest_version() -> str | None:
    """Return PyPI's current release when available; the package manager remains authoritative."""
    try:
        response = httpx.get(PYPI_METADATA, timeout=5.0)
        response.raise_for_status()
        version = response.json().get("info", {}).get("version")
        return version if isinstance(version, str) and version else None
    except (httpx.HTTPError, ValueError, AttributeError):
        return None


def arguments() -> list[str]:
    """What the installer is asked to do: refresh the agents set up for this user, and never add one."""
    recorded = {entry.get("agent") for entry in manifest.load()["installs"].values() if entry.get("scope") == "user"}
    return [name for name in AGENTS if name in recorded] or ["--hm-only"]


def run_windows(args: list[str]) -> str:
    """Upgrade the current installation after its running launcher exits."""
    from . import program, windows_lifecycle

    copy = program.running()
    removal = program.how_to_remove(copy)
    command = removal.command
    if command[1:3] == ["tool", "uninstall"]:
        # A cached index can report "Nothing to upgrade" immediately after a release.
        upgrade = [command[0], "tool", "upgrade", "--no-cache", command[3]]
    elif len(command) > 2 and command[1] == "uninstall" and "pipx" in os.path.basename(command[0]).lower():
        upgrade = [command[0], "upgrade", command[-1]]
    elif command[1:4] == ["-m", "pip", "uninstall"]:
        upgrade = [command[0], "-m", "pip", "install", "--upgrade", program.PACKAGE]
        if copy.user_site:
            upgrade.append("--user")
    else:
        raise SetupError("cannot determine how this hm installation should be upgraded")
    commands = [upgrade]
    if args != ["--hm-only"]:
        hm = shutil.which("hm")
        if hm is None:
            raise SetupError("hm is not on PATH; add it before updating its agent integrations")
        commands.extend([[hm, "setup", *args], [hm, "doctor"]])
    return str(windows_lifecycle.start(commands, env=removal.env, update=True))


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
