"""The HyperMemory plugin and MCP connector in Codex, which the CLI setup replaces.

Codex keeps both in $CODEX_HOME/config.toml, which the Codex command line and the ChatGPT app share.
What is there is read from that file; Codex's own commands remove it (`codex plugin`, `codex mcp`).
They report success for names they do not have, so a removal is checked in the file. They also leave
the folder a plugin keeps its data in, so hm deletes that one itself.

ChatGPT's chats are something else: a connection there belongs to the person's ChatGPT account. It
stays after a plugin is uninstalled, and no program on this computer can remove it.
OpenAI's documentation: https://learn.chatgpt.com/docs/plugins and https://learn.chatgpt.com/docs/extend/mcp
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from .claude_plugin import COMMAND_TIMEOUT, PLUGIN_NAME, Existing, Findings, is_ours
from .paths import SetupError, codex_home

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

# Where the ChatGPT app for macOS brings Codex along; people who only have the app have no `codex` on PATH.
_IN_APP = "ChatGPT.app/Contents/Resources/codex-cli/bin/codex"
CHATGPT_NOTE = (
    "If you also connected HyperMemory in ChatGPT's own chats, that belongs to your ChatGPT account. Remove it "
    "at https://chatgpt.com/plugins: no program on this computer can do that for you."
)


def program() -> str | None:
    """Codex's command line, on PATH or inside the app; None when neither is there."""
    found = shutil.which("codex")
    if found:
        return found
    for applications in (Path("/Applications"), Path.home() / "Applications"):
        if os.access(applications / _IN_APP, os.X_OK):
            return str(applications / _IN_APP)
    return None


def _program() -> str:
    """The same for a removal, which cannot go on without it."""
    found = program()
    if found is None:
        raise SetupError(
            "HyperMemory is already in Codex, but Codex's command line, which removes it, was not found. "
            "Remove it in Codex, under Plugins or under Settings > MCP servers, and run this again"
        )
    return found


def _codex(*args: str) -> None:
    command = [_program(), *args]
    shown = " ".join(["codex", *args])
    try:
        result = subprocess.run(
            command,
            cwd=Path.home(),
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


def _config(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        raise SetupError(f"{path} could not be read ({exc}); fix it and rerun") from exc


def _table(config: dict[str, Any], name: str) -> dict[str, Any]:
    value = config.get(name)
    return value if isinstance(value, dict) else {}


def _connectors(config: dict[str, Any]) -> list[str]:
    return [name for name, server in _table(config, "mcp_servers").items() if is_ours(server)]


def _plugins(config: dict[str, Any]) -> list[str]:
    return [name for name in _table(config, "plugins") if name.split("@")[0] == PLUGIN_NAME]


def _existing() -> list[Existing]:
    config = _config(codex_home() / "config.toml")
    found = []
    for name in _plugins(config):
        found.append(Existing("plugin", name))
        # Codex names the folder after the plugin and its marketplace.
        data = codex_home() / "plugins" / "data" / name.replace("@", "-")
        if data.is_dir():
            found.append(Existing("data", str(data)))
    return found + [Existing("connector", name) for name in _connectors(config)]


def find(scope: str, cwd: Path) -> Findings:
    """What is in the way of a setup. Codex installs plugins for every project, so `scope` changes nothing."""
    del scope
    findings = Findings(existing=_existing())
    if findings.existing:
        _program()  # say now, before anything is changed, when nothing could remove it
    for folder in (cwd.resolve(), *cwd.resolve().parents):
        project = folder / ".codex" / "config.toml"
        if project.is_file() and project.resolve() != (codex_home() / "config.toml").resolve():
            config = _config(project)
            names = ", ".join(_plugins(config) + _connectors(config))
            if names:
                findings.notes.append(
                    f"{project} sets up HyperMemory for this project as well ({names}). Remove it from that file: "
                    "Codex's own commands do not change project files."
                )
    return findings


def remove(item: Existing) -> list[str]:
    """Remove one thing, and check that it is gone."""
    if item.kind == "data":
        shutil.rmtree(item.name)
    elif item.kind == "plugin":
        _codex("plugin", "remove", item.name)
    else:
        _codex("mcp", "remove", item.name)
    if item in _existing():
        raise SetupError("Codex said it was removed, but it is still in its settings; remove it there by hand")
    return [f"removed {item.describe()}"]
