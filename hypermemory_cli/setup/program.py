"""The hm programs on this computer: finding every copy, and removing one with the tool that installed it.

A package manager only removes the program. What `hm setup` put into the agents has to go first,
while hm is still there to do it; `hm uninstall` takes care of that order.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .paths import SetupError

PACKAGE = "hypermemory-cli"
TIMEOUT = 120

# Run by the Python a copy of hm uses; fails when that Python does not have our package.
_DESCRIBE = """
import importlib.metadata, importlib.util, json, os, site, sys
package = importlib.metadata.distribution("hypermemory-cli")
origin = json.loads(package.read_text("direct_url.json") or "{}")
print(json.dumps({
    "version": package.version,
    "prefix": sys.prefix,
    "editable": bool(origin.get("dir_info", {}).get("editable")),
    "pip": importlib.util.find_spec("pip") is not None,
    "user_site": os.path.normcase(os.path.abspath(str(package.locate_file("")))) == os.path.normcase(os.path.abspath(site.getusersitepackages())),
}))
"""


@dataclass
class Copy:
    """One installed hypermemory-cli."""

    python: str
    version: str
    prefix: Path
    editable: bool
    pip: bool
    user_site: bool = False


@dataclass
class Removal:
    """The command that removes a copy, and what it needs in its environment to find that copy."""

    command: list[str]
    env: dict[str, str] = field(default_factory=dict)

    def __str__(self) -> str:
        return " ".join([Path(self.command[0]).name, *self.command[1:]])


def describe(python: str) -> Copy | None:
    """The hypermemory-cli that this Python has, or None."""
    try:
        if os.name == "nt":
            # -I excludes Python's user site, where `pip install --user` installs hm.
            # Preserve PYTHONUSERBASE but do not import from the caller's working directory or PYTHONPATH.
            env = {key: value for key, value in os.environ.items() if key.upper() not in {"PYTHONPATH", "PYTHONHOME"}}
            result = subprocess.run(
                [python, "-c", _DESCRIBE], cwd=Path(python).resolve().parent, env=env,
                capture_output=True, text=True, timeout=TIMEOUT, check=False,
            )
        else:
            result = subprocess.run(
                [python, "-I", "-c", _DESCRIBE], capture_output=True, text=True, timeout=TIMEOUT, check=False
            )
        if result.returncode != 0:
            return None
        data = json.loads(result.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    return Copy(python, data["version"], Path(data["prefix"]), data["editable"], data["pip"], data.get("user_site", False))


@dataclass
class Found:
    """A command called hm. `copy` is None when it does not run as ours; `ours` tells broken from not ours."""

    command: Path
    ours: bool
    copy: Copy | None


def _look_at(command: Path) -> Found:
    """What an hm command is, from its first lines: uv, pipx and pip write the Python to use there."""
    try:
        with command.open("rb") as handle:
            start = handle.read(4096).decode("utf-8", "replace")
    except OSError:
        return Found(command, ours=False, copy=None)
    if "hypermemory_cli" not in start:
        return Found(command, ours=False, copy=None)
    # A path that is long or has spaces stands in a second line: '''exec' "/path/python" "$0" "$@"
    python = re.match(r"#!/bin/sh\n'''exec' \"?([^\"\n]+?)\"? \"\$0\"", start) or re.match(r"#!\s*(\S+)", start)
    return Found(command, ours=True, copy=describe(python.group(1)) if python else None)


def find_all(search: str) -> list[Found]:
    """Every hm in the directories of a PATH, in the order a terminal looks."""
    found: dict[Path, Found] = {}
    for directory in filter(None, search.split(os.pathsep)):
        command = Path(directory) / "hm"
        if os.access(command, os.X_OK) and not command.is_dir() and command.resolve() not in found:
            found[command.resolve()] = _look_at(command)
    return list(found.values())


def _tool(name: str) -> str:
    """The path of uv or pipx; also where their installers put them when PATH does not have it."""
    home = Path.home()
    places = [os.environ.get("XDG_BIN_HOME"), home / ".local/bin", home / ".cargo/bin"]
    places += ["/opt/homebrew/bin", "/usr/local/bin"]
    found = shutil.which(name) or shutil.which(name, path=os.pathsep.join(str(p) for p in places if p))
    if found is None:
        raise SetupError(f"hm was installed with {name}, but {name} is not on this computer any more")
    return found


def how_to_remove(copy: Copy) -> Removal:
    """Raises SetupError for a copy that cannot be removed from here."""
    prefix = copy.prefix
    if (prefix / "uv-receipt.toml").is_file():
        # The directory names the tool and its parent is uv's tool directory, also when it was moved.
        return Removal([_tool("uv"), "tool", "uninstall", prefix.name], {"UV_TOOL_DIR": str(prefix.parent)})
    if (prefix / "pipx_metadata.json").is_file():
        return Removal([_tool("pipx"), "uninstall", prefix.name], {"PIPX_HOME": str(prefix.parent.parent)})
    if copy.editable:
        raise SetupError("it runs from its source code, so there is no installed program to remove")
    if copy.pip:
        return Removal([copy.python, "-m", "pip", "uninstall", "--yes", PACKAGE])
    return Removal([_tool("uv"), "pip", "uninstall", "--python", copy.python, PACKAGE])


def running() -> Copy:
    """The hm that is running now."""
    copy = describe(sys.executable)
    if copy is None:
        raise SetupError("this hm is not an installed program")
    return copy


def remove(removal: Removal) -> None:
    """Remove a copy. The running hm has its code in memory, so it can still finish after its own removal."""
    if os.name == "nt":
        raise SetupError(f"Windows cannot remove a program while it runs. Run: {removal}")
    try:
        result = subprocess.run(
            removal.command,
            env={**os.environ, **removal.env},
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SetupError(f"`{removal}` did not work: {exc}") from exc
    if result.returncode != 0:
        raise SetupError(f"`{removal}` did not work: {(result.stderr or result.stdout).strip()}")


def _remove_found(found: Found) -> str:
    """Remove one other copy, or the dead command that a vanished one left; says what went."""
    if found.copy is None:
        found.command.unlink()
        return f"hm that no longer works at {found.command}"
    remove(how_to_remove(found.copy))
    return f"hm {found.copy.version} at {found.command}"


def _try_to_remove(found: Found) -> tuple[str, bool]:
    try:
        return _remove_found(found), True
    except (SetupError, OSError) as exc:
        return f"{found.command}: {exc}", False


def remove_others(search: str) -> tuple[list[str], list[str]]:
    """Remove every other copy of our hm on a PATH; what was removed, and what is still there and why."""
    mine = Path(sys.prefix).resolve()
    others = [f for f in find_all(search) if f.ours and (f.copy is None or f.copy.prefix.resolve() != mine)]
    results = [_try_to_remove(found) for found in others]
    return [text for text, gone in results if gone], [text for text, gone in results if not gone]
