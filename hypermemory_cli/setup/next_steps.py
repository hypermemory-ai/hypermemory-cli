"""What the person has to do after `hm setup`: only what no program can do for them.

Printed at the end of `hm setup`, and by the hidden `hm next-steps` as the last thing install.sh shows.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from . import cloud, codex_hooks, manifest
from .paths import SetupError

_CLAUDE = [
    "Quit Claude completely and open it again. Then start a new conversation: older ones do not have HyperMemory.",
    "There is nothing to approve. Claude may already run the memory commands without asking you.",
    "HyperMemory works in the background in Claude Code on this computer, which is the Code tab of the Claude app and "
    "`claude` in the terminal. You will not see this setup under Connectors or Plugins.",
]
_CLOUD = {
    None: "Claude's cloud sessions do not have HyperMemory yet. To add it, run `hm cloud setup`.",
    cloud.CHANGED: "The setup script for Claude's cloud sessions has changed. Paste the new one: `hm cloud setup`.",
}
_CODEX_RESTART = "Quit the ChatGPT app completely and open it again. Then start a new Codex conversation."
_CODEX_APPROVE = (
    "Approve HyperMemory once: open Settings > Hooks in the ChatGPT app and approve the three hooks whose names start "
    "with HyperMemory. In the terminal, start `codex` and enter /hooks instead. Until you do, Codex does not search or "
    "save by itself."
)
_CODEX_APPROVED = "There is nothing to approve: you already approved the HyperMemory hooks."
_CODEX_WHERE = (
    "You will not see HyperMemory under Plugins. It works in the background in Codex. ChatGPT's normal chats cannot "
    "use it."
)
_CHECK = 'To see that it works, ask in a new conversation: "What do you remember about my projects?"'


def _claude(entries: list[dict[str, Any]]) -> list[str]:
    steps = list(_CLAUDE)
    if any(entry["scope"] == "project" for entry in entries):
        steps.insert(1, "Claude asks once whether you trust the project's hooks. Say yes.")
    # A person who said no was told about the command then.
    if any(entry["scope"] == "user" for entry in entries) and cloud.status() in _CLOUD:
        steps.append(_CLOUD[cloud.status()])
    return steps


def _approved(hooks: dict[str, Any]) -> bool:
    try:
        return not codex_hooks.not_approved(hooks)
    except SetupError:
        return False  # Codex cannot say, so the person should look


def _codex(entries: list[dict[str, Any]]) -> list[str]:
    with_hooks = [entry["hooks"] for entry in entries if entry.get("hooks")]
    steps = [_CODEX_RESTART]
    if with_hooks:
        steps.append(_CODEX_APPROVED if all(map(_approved, with_hooks)) else _CODEX_APPROVE)
    return [*steps, _CODEX_WHERE]


def _restart(title: str) -> Callable[[list[dict[str, Any]]], list[str]]:
    return lambda _entries: [f"Start a new {title} session. There is nothing to approve."]


_STEPS: dict[str, tuple[str, Callable[[list[dict[str, Any]]], list[str]]]] = {
    "claude": ("Claude", _claude),
    "codex": ("Codex", _codex),
    "hermes": ("Hermes", _restart("Hermes")),
    "kimi": ("Kimi Code", _restart("Kimi Code")),
    "openclaw": ("OpenClaw", _restart("OpenClaw")),
}


def lines() -> list[str]:
    """The steps for every agent that is set up on this computer; nothing when there is none."""
    entries = list(manifest.load()["installs"].values())
    result: list[str] = []
    for agent, (title, steps) in _STEPS.items():
        own = [entry for entry in entries if entry.get("agent") == agent]
        if own:
            result += ["", title]
            result += [f"  {number}. {step}" for number, step in enumerate(steps(own), start=1)]
    if not result:
        return []
    return ["What you need to do now", *result, "", _CHECK]
