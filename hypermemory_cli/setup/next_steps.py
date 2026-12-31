"""The end of an install: what only the person can do, if anything, and that HyperMemory is there.

Nothing is said that solves itself. A new conversation reads the hooks, rules and skill from its start in every
agent, so no app has to be restarted. Codex is the exception: it runs new hooks only after the person approved them.
"""

from __future__ import annotations

from typing import Any

from . import agents, cloud, codex_hooks, manifest
from .paths import SetupError

CODEX_APPROVE = (
    "Codex runs hooks only after you approve them: reopen the ChatGPT app and approve the three HyperMemory hooks "
    "under Settings > Hooks, or enter /hooks in `codex`."
)
CLAUDE_TRUST = "Claude asks once whether you trust this project's hooks. Say yes."
CLOUD = "Claude's cloud sessions do not have HyperMemory yet. `hm cloud setup` adds it."


def _waits_for_approval(entries: list[dict[str, Any]]) -> bool:
    """Whether Codex has hooks of ours that the person did not approve yet."""
    for entry in entries:
        if entry.get("hooks"):
            try:
                if codex_hooks.not_approved(entry["hooks"]):
                    return True
            except SetupError:
                return True  # Codex cannot say, so the person should look
    return False


def lines(*, checked: bool) -> list[str]:
    """What is left to do, then one sentence about the result. `checked`: `hm doctor` has just confirmed it.

    Empty when no agent is set up on this computer.
    """
    installs: dict[str, list[dict[str, Any]]] = {}
    for entry in manifest.load()["installs"].values():
        installs.setdefault(str(entry.get("agent")), []).append(entry)
    ready = [name for name in agents.REGISTRY if name in installs]
    if not ready:
        return []
    steps = []
    if "codex" in installs and _waits_for_approval(installs["codex"]):
        steps.append(CODEX_APPROVE)
        ready.remove("codex")
    scopes = {entry["scope"] for entry in installs.get("claude", [])}
    if "project" in scopes:
        steps.append(CLAUDE_TRUST)
    if "user" in scopes and cloud.status() is None:
        steps.append(CLOUD)
    if not ready:
        return [*steps, "Then HyperMemory works in every new Codex conversation."]
    verb = "works" if checked else "is set up"
    return [*steps, f"HyperMemory {verb} in {agents.titles(ready)}. Every new conversation has it."]
