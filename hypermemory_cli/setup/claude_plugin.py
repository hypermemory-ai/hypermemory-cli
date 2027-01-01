"""The HyperMemory plugin and MCP connector in Claude Code, which the CLI setup replaces.

People use either the plugin or the CLI: with both, every message is recalled and saved twice.
`hm setup claude` finds what is there and removes it after the CLI is in place, without a question.

Claude Code removes its own plugins and connectors (`claude plugin`, `claude mcp`). The Claude desktop app
keeps its connectors in a file of its own, which its Code tab loads too; no command edits that one, so this
module does. What belongs to the person's Claude account cannot be removed by any program: a plugin synced
from there is turned off on this computer, and the installer blocks a connector from there. Neither leaves
the person anything to do.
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
from typing import Any
from urllib.parse import urlsplit

from .fileops import BLOCK_BEGIN, atomic_write, read_json_object, write_json_object
from .paths import SetupError, claude_dir

PLUGIN_NAME = "hypermemory"
DOMAIN = "hypermemory.io"
ACCOUNT_CONNECTORS = "https://claude.ai/customize/connectors"
COMMAND_TIMEOUT = 60.0
# The task plugin 2.17 had the Claude app schedule, and the helper it ran.
NIGHTLY_TASK = "hypermemory-nightly-update"

# What plugin versions before 3.0 wrote into CLAUDE.md files: from its heading to its last sentence.
_OLD_INSTRUCTIONS = re.compile(
    r"# HyperMemory — mandatory, every turn, no exceptions\n.*?Never wait for, poll, or inspect the writer\.\n?",
    re.S,
)


@dataclass(frozen=True)
class Existing:
    """One thing the CLI replaces."""

    kind: str  # plugin, connector, instructions, helper or data
    name: str  # plugin id, connector name, or file path
    # Claude Code's: user, project, local; synced for a plugin from the Claude account; desktop for the Claude app
    scope: str = "user"
    folder: Path | None = None  # the project it belongs to; None for every project

    def describe(self) -> str:
        if self.kind == "instructions":
            return f"the plugin's instructions in {self.name}"
        if self.kind == "helper":
            return f"the plugin's update helper {self.name}"
        if self.kind == "data":
            return f"the plugin's saved data in {self.name}"
        what = "plugin" if self.kind == "plugin" else "MCP connector"
        if self.scope == "synced":
            return f"{what} {self.name}, from your Claude account"
        if self.scope == "desktop":
            return f"{what} {self.name}, in the Claude desktop app"
        personal = " (only for you)" if self.scope == "local" else ""
        return f"{what} {self.name}, in {self.folder or 'every project'}{personal}"


@dataclass
class Findings:
    existing: list[Existing] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # what only the person can check or remove


def _state_file() -> Path:
    """Where Claude Code keeps its connectors and the projects it knows."""
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(configured).expanduser() if configured else Path.home()) / ".claude.json"


def trusts(folder: Path) -> bool:
    """Whether the person told Claude Code to trust this project, or a folder it is in.

    Claude runs the project's hooks only then.
    """
    projects = _object((read_json_object(_state_file()) or {}).get("projects"))
    real = folder.resolve()
    names = map(str, (folder, *folder.parents, real, *real.parents))
    return any(_object(projects.get(name)).get("hasTrustDialogAccepted") is True for name in names)


def desktop_config() -> Path:
    """Where the Claude desktop app keeps the connectors that run on this computer."""
    if sys.platform == "darwin":
        folder = Path.home() / "Library" / "Application Support"
    elif os.name == "nt":
        folder = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    else:
        folder = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return folder / "Claude" / "claude_desktop_config.json"


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _claude(*args: str, cwd: Path | None = None) -> str:
    """Run Claude Code's own command; its message when it refuses."""
    command = [(shutil.which("claude") or "claude") if os.name == "nt" else "claude", *args]
    shown = " ".join(command)
    try:
        result = subprocess.run(
            command,
            cwd=cwd or Path.home(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=COMMAND_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SetupError(f"`{shown}` did not run: {exc}") from exc
    if result.returncode != 0:
        raise SetupError(f"`{shown}` failed: {(result.stderr or result.stdout).strip()[:300]}")
    return result.stdout


def _plugins() -> list[Existing]:
    text = _claude("plugin", "list", "--json")
    try:
        listed = json.loads(text)
    except ValueError as exc:
        raise SetupError("`claude plugin list --json` printed no list; update Claude Code and rerun") from exc
    if not isinstance(listed, list):
        raise SetupError("`claude plugin list --json` printed no list; update Claude Code and rerun")
    found = []
    for entry in map(_object, listed):
        plugin, scope = str(entry.get("id", "")), str(entry.get("scope", ""))
        if plugin.split("@")[0] != PLUGIN_NAME:
            continue
        # Turned off is as far as an account's plugin can be removed here.
        if scope == "synced" and not entry.get("enabled"):
            continue
        path = entry.get("projectPath")
        folder = Path(path) if path else None
        if folder is None or folder.is_dir():
            found.append(Existing("plugin", plugin, scope, folder))
    return found


def is_ours(server: Any) -> bool:
    """Whether a connector's address, or one it hands to a bridge command, is HyperMemory's MCP server."""
    config = _object(server)
    arguments = config.get("args")
    addresses = [config.get("url"), *(arguments if isinstance(arguments, list) else [])]
    for address in addresses:
        if not isinstance(address, str) or "://" not in address:
            continue
        parts = urlsplit(address)
        host = parts.hostname or ""
        if (host == DOMAIN or host.endswith(f".{DOMAIN}")) and parts.path.rstrip("/") == "/mcp":
            return True
    return False


def _ours(servers: Any, scope: str, folder: Path | None = None) -> list[Existing]:
    return [Existing("connector", name, scope, folder) for name, server in _object(servers).items() if is_ours(server)]


def _connectors(state: dict[str, Any], folders: list[Path], notes: list[str]) -> list[Existing]:
    found = _ours(state.get("mcpServers"), "user")
    projects = _object(state.get("projects"))
    for folder in folders:
        found += _ours(_object(projects.get(str(folder))).get("mcpServers"), "local", folder)
        try:
            shared = read_json_object(folder / ".mcp.json") or {}
        except (SetupError, OSError) as exc:
            notes.append(f"not checked for a HyperMemory connector: {exc}")
            continue
        found += _ours(shared.get("mcpServers"), "project", folder)
    return found


def _desktop_connectors(notes: list[str]) -> list[Existing]:
    """Those of the Claude desktop app, which its Code tab loads next to Claude Code's own."""
    try:
        config = read_json_object(desktop_config()) or {}
    except (SetupError, OSError) as exc:
        notes.append(f"not checked for a HyperMemory connector: {exc}")
        return []
    return _ours(config.get("mcpServers"), "desktop")


def _remove_from_desktop(name: str) -> None:
    """Take one connector out of the desktop app's file. Read again, because the app writes that file as well."""
    path = desktop_config()
    config = read_json_object(path) or {}
    if _object(config.get("mcpServers")).pop(name, None) is not None:
        write_json_object(path, config)


def _repository(folder: Path) -> Path:
    """The repository `folder` is in, or the folder itself."""
    return next((parent for parent in (folder, *folder.parents) if (parent / ".git").exists()), folder)


def _without_old_instructions(text: str) -> str:
    match = _OLD_INSTRUCTIONS.search(text)
    # A span that reaches into the block of `hm setup` is not the plugin's text.
    if match is None or BLOCK_BEGIN in match.group():
        return text
    before, after = text[: match.start()].rstrip("\n"), text[match.end() :].lstrip("\n")
    if before and after:
        return f"{before}\n\n{after}"
    return f"{before}\n" if before else after


def _leftovers(folders: list[Path], notes: list[str]) -> list[Existing]:
    """What older plugin versions wrote outside their own folder."""
    files = [claude_dir() / "CLAUDE.md", *(_repository(folder) / "CLAUDE.md" for folder in folders)]
    found = []
    for path in dict.fromkeys(files):
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            notes.append(f"not checked for the plugin's instructions: {path}: {exc}")
            continue
        if _without_old_instructions(text) != text:
            found.append(Existing("instructions", str(path)))
    helper = claude_dir() / "hypermemory" / "hm_skills.py"
    if helper.is_file():
        found.append(Existing("helper", str(helper)))
    return found


def _notes(state: dict[str, Any]) -> list[str]:
    notes = []
    seen = state.get("claudeAiMcpEverConnected")
    if any(PLUGIN_NAME in str(name).lower() for name in (seen if isinstance(seen, list) else [])):
        notes.append(
            f"Claude has used a HyperMemory connector from your Claude account ({ACCOUNT_CONNECTORS}). Leave it "
            "there for Claude's cloud sessions and chats. On this computer `hm setup` blocks it, because hm does its "
            "job."
        )
    if (claude_dir() / "scheduled-tasks" / NIGHTLY_TASK).is_dir():
        notes.append(
            f"The plugin scheduled the task {NIGHTLY_TASK} in the Claude app. Delete it there, under scheduled tasks."
        )
    return notes


def find(scope: str, cwd: Path) -> Findings:
    """What is in the way of a setup in this scope: everything for user, this repository's for project."""
    state = read_json_object(_state_file()) or {}
    here = _repository(cwd.resolve())
    known = [Path(name) for name in _object(state.get("projects"))] if scope == "user" else []
    # By real path, so a project known by a symlinked path is not found twice; its own spelling is kept.
    by_path: dict[Path, Path] = {}
    for folder in [*known, here]:
        if folder.is_dir():
            by_path.setdefault(folder.resolve(), folder)
    folders = list(by_path.values())
    findings = Findings(notes=_notes(state))
    if shutil.which("claude") is None:
        findings.notes.append(
            "The `claude` command is not on your PATH, so hm could not check for the HyperMemory plugin. "
            "If you have it, remove it in Claude under plugins."
        )
    else:
        for plugin in _plugins():
            if scope == "user" or plugin.folder is None or plugin.folder.resolve() == here:
                findings.existing.append(plugin)
    findings.existing += _connectors(state, folders, findings.notes)
    if scope == "user":  # the app has one list, for every project
        findings.existing += _desktop_connectors(findings.notes)
    findings.existing += _leftovers(folders, findings.notes)
    return findings


def named(existing: list[Existing]) -> str:
    """What was found, in the words of a question."""
    kinds = {item.kind for item in existing}
    if {"plugin", "connector"} <= kinds:
        return "the HyperMemory plugin and MCP connector"
    if "plugin" in kinds:
        return "the HyperMemory plugin"
    if "connector" in kinds:
        return "the HyperMemory MCP connector"
    return "what is left of the HyperMemory plugin"


def remove(item: Existing) -> list[str]:
    """Remove one thing; what was done, and what is left for the person to do."""
    if item.kind == "plugin" and item.scope == "synced":
        _claude("plugin", "disable", item.name, "--scope", "user")
        return [f"turned off {item.describe()}, on this computer"]
    if item.kind == "plugin":
        _claude("plugin", "uninstall", item.name, "--scope", item.scope, cwd=item.folder)
    elif item.kind == "connector" and item.scope == "desktop":
        _remove_from_desktop(item.name)
    elif item.kind == "connector":
        _claude("mcp", "remove", item.name, "--scope", item.scope, cwd=item.folder)
    elif item.kind == "instructions":
        path = Path(item.name)
        kept = _without_old_instructions(path.read_text(encoding="utf-8"))
        if kept.strip():
            atomic_write(path, kept)
        else:
            path.unlink()  # the plugin's text was all there was
    else:
        Path(item.name).unlink()
    return [f"removed {item.describe()}"]
