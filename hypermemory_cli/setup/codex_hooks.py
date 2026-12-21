"""Which HyperMemory hooks the person has approved in Codex.

Codex runs a hook only after the person approved exactly this definition of it: after any change, also
of its name, it is skipped until it is approved again. The approvals are fingerprints in config.toml that
only Codex can judge, so hm asks Codex itself, over the interface the ChatGPT app uses (`codex app-server`).
"""

from __future__ import annotations

import json
import subprocess
import threading
from pathlib import Path
from typing import IO, Any

from .. import __version__
from .claude_plugin import COMMAND_TIMEOUT
from .codex_plugin import program
from .paths import SetupError

# "managed" is set by an administrator, who approved it for everyone.
_APPROVED = ("trusted", "managed")


def _answer(stdout: IO[str], request: int) -> dict[str, Any]:
    """The result of `request`; Codex sends notifications in between."""
    for line in stdout:
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(message, dict) and message.get("id") == request:
            if not isinstance(message.get("result"), dict):
                raise SetupError(f"Codex could not list its hooks: {str(message.get('error'))[:200]}")
            return message["result"]
    raise SetupError("Codex did not answer when asked for its hooks")


def _listed(folder: Path) -> list[dict[str, Any]]:
    """Every hook Codex knows when it works in `folder`."""
    command = program()
    if command is None:
        raise SetupError("Codex's command line was not found")

    def send(message: dict[str, Any]) -> None:
        process.stdin.write(json.dumps(message) + "\n")
        process.stdin.flush()

    try:
        with subprocess.Popen(
            [command, "app-server"],
            cwd=folder,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        ) as process:
            # Ends the wait below when Codex hangs: its output then closes without an answer.
            timer = threading.Timer(COMMAND_TIMEOUT, process.kill)
            timer.start()
            try:
                client = {"name": "hypermemory-cli", "title": "HyperMemory CLI", "version": __version__}
                send({"id": 1, "method": "initialize", "params": {"clientInfo": client}})
                _answer(process.stdout, 1)
                send({"method": "initialized"})
                send({"id": 2, "method": "hooks/list", "params": {"cwds": [str(folder)]}})
                entries = _answer(process.stdout, 2).get("data", [])
            finally:
                timer.cancel()
                process.kill()
    except OSError as exc:
        raise SetupError(f"Codex could not be asked for its hooks: {exc}") from exc
    return [hook for entry in entries for hook in entry.get("hooks", [])]


def not_approved(hooks: dict[str, Any]) -> list[str]:
    """The events of this manifest entry whose hook Codex does not run; raises SetupError when Codex cannot say."""
    running = {
        (hook.get("eventName"), hook.get("command"))
        for hook in _listed(Path(hooks["path"]).parent.parent)
        if hook.get("trustStatus") in _APPROVED and hook.get("enabled")
    }
    # Codex writes the event SessionStart as sessionStart here.
    return [
        event for event, command in hooks["commands"].items() if (event[0].lower() + event[1:], command) not in running
    ]
