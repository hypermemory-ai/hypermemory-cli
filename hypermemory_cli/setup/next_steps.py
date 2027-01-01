"""The end of an install: what only the person can do, if anything, and that HyperMemory is there.

Nothing is said that solves itself. A new conversation reads the hooks, rules and skill from its start in every
agent, so no app has to be restarted. Codex is the exception: it runs new hooks only after the person approved them.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..tasks import Task, hand_over
from . import agents, claude_plugin, codex_hooks, manifest, weekly_job
from .paths import SetupError


def _codex_approved(entries: list[dict[str, Any]]) -> bool | None:
    """Whether the person approved all our hooks in Codex; None when Codex cannot say."""
    try:
        return not any(codex_hooks.not_approved(entry["hooks"]) for entry in entries if entry.get("hooks"))
    except SetupError:
        return None


def codex_task(entries: list[dict[str, Any]]) -> Task:
    return Task(
        title="approve HyperMemory in Codex",
        steps=(
            "Quit the ChatGPT app and open it again.",
            "Open Settings > Hooks.",
            "Approve the three hooks whose names start with HyperMemory.",
        ),
        other_way="Only use Codex in the terminal? Start `codex`, enter /hooks and approve the same three.",
        why="Codex runs a hook only after you approve it. Until then Codex does not search or save your memory.",
        done=lambda: _codex_approved(entries),
    )


def _claude_trusts(folder: str) -> bool | None:
    """Whether the person told Claude to trust this project; None when Claude has not recorded it."""
    try:
        return claude_plugin.trusts(Path(folder))
    except (SetupError, OSError):
        return None


def claude_task(folder: str) -> Task:
    return Task(
        title="let Claude use HyperMemory in this project",
        steps=(f"Open Claude Code in {folder}.", "Claude asks whether you trust this folder. Say yes."),
        why="Claude runs a project's hooks only after you trust its folder. Until then it has no memory there.",
        done=lambda: _claude_trusts(folder),
    )


def finish(*, checked: bool) -> str | None:
    """Hand over what is left to do, one task at a time; then one sentence about the result.

    `checked`: `hm doctor` has just confirmed it. None when no agent is set up on this computer.
    """
    installs: dict[str, list[dict[str, Any]]] = {}
    for entry in manifest.load()["installs"].values():
        installs.setdefault(str(entry.get("agent")), []).append(entry)
    ready = [name for name in agents.REGISTRY if name in installs]
    if not ready:
        return None
    codex = [entry for entry in installs.get("codex", []) if Path(entry["base"]).is_dir()]
    if any(entry.get("hooks") for entry in codex) and not _codex_approved(codex) and not hand_over(codex_task(codex)):
        ready.remove("codex")
    for entry in installs.get("claude", []):
        # A project that was deleted since has nothing to trust.
        if entry["scope"] == "project" and Path(entry["base"]).is_dir() and not _claude_trusts(entry["base"]):
            hand_over(claude_task(entry["base"]))
    if any(entry["scope"] == "user" and entry.get("hooks") for entry in installs.get("claude", [])):
        weekly_job.offer()
    if not ready:
        return "HyperMemory works in Codex as soon as you approved its hooks."
    verb = "works" if checked else "is set up"
    return f"HyperMemory {verb} in {agents.titles(ready)}. Every new conversation has it."
