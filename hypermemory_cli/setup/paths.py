"""Where each agent keeps its configuration, per install scope."""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

SKILL_NAME = "hypermemory-cli"
SKILL_VARIANT = "cli"
WRITER_AGENT_NAME = "hypermemory-memory-writer"
SHIM_NAME = "hm-hook.py" if os.name == "nt" else "hm-hook.sh"


class SetupError(Exception):
    """A setup, uninstall or doctor step that cannot proceed; the message says why."""


def hm_config_dir() -> Path:
    """The hm CLI's own config directory (~/.config/hypermemory)."""
    from .. import config

    return Path(config.CONFIG_DIR)


def manifest_path() -> Path:
    return hm_config_dir() / "setup-manifest.json"


def skill_cache_path() -> Path:
    return hm_config_dir() / "skill-cache" / f"{SKILL_VARIANT}.json"


def hook_state_dir(agent: str) -> Path:
    return hm_config_dir() / "hook-state" / agent


def claude_dir() -> Path:
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(configured).expanduser() if configured else Path.home() / ".claude"


def codex_home() -> Path:
    configured = os.environ.get("CODEX_HOME")
    return Path(configured).expanduser() if configured else Path.home() / ".codex"


def git_root(start: Path) -> Path:
    """The enclosing git work tree of `start`; project scope requires one."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=start,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SetupError(f"cannot run git to find the project root: {exc}") from exc
    if result.returncode != 0 or not result.stdout.strip():
        raise SetupError(
            f"{start} is not inside a git repository; run project-scope setup from your project, or use --scope user"
        )
    return Path(result.stdout.strip()).resolve()


@dataclass(frozen=True)
class Layout:
    """Every path one (agent, scope) install touches."""

    agent: str
    scope: str
    base: Path  # ~/.claude, $CODEX_HOME, or the project root
    shim: Path
    hooks_file: Path
    skill_file: Path
    instructions_file: Path
    writer_agent_file: Path | None
    shim_reference: str  # how hook commands name the shim
    rules_file: Path | None = None  # Codex: the commands it may run without asking

    @property
    def key(self) -> str:
        return f"{self.agent}:{self.scope}:{self.base}"

    def hook_command(self, event: str) -> str:
        if os.name == "nt":
            return f'"{Path(sys.executable).as_posix()}" "{self.shim.as_posix()}" hook {event} --agent {self.agent}'
        return f"/bin/sh {self.shim_reference} hook {event} --agent {self.agent}"


def layout(agent: str, scope: str, cwd: Path | None = None) -> Layout:
    if agent == "claude":
        if scope == "user":
            base = claude_dir()
            shim = base / "hooks" / "hypermemory" / SHIM_NAME
            return Layout(
                agent=agent,
                scope=scope,
                base=base,
                shim=shim,
                hooks_file=base / "settings.json",
                skill_file=base / "skills" / SKILL_NAME / "SKILL.md",
                instructions_file=base / "CLAUDE.md",
                writer_agent_file=base / "agents" / f"{WRITER_AGENT_NAME}.md",
                shim_reference=f'"{shim}"',
            )
        root = git_root(cwd or Path.cwd())
        return Layout(
            agent=agent,
            scope=scope,
            base=root,
            shim=root / ".claude" / "hooks" / "hypermemory" / SHIM_NAME,
            hooks_file=root / ".claude" / "settings.json",
            skill_file=root / ".claude" / "skills" / SKILL_NAME / "SKILL.md",
            instructions_file=root / "CLAUDE.md",
            writer_agent_file=root / ".claude" / "agents" / f"{WRITER_AGENT_NAME}.md",
            # Claude Code exports CLAUDE_PROJECT_DIR to hook commands, so the
            # checked-in settings stay valid on every clone of the repository.
            shim_reference=f'"$CLAUDE_PROJECT_DIR/.claude/hooks/hypermemory/{SHIM_NAME}"',
        )
    if agent == "codex":
        if scope == "user":
            base = codex_home()
            shim = base / "hooks" / "hypermemory" / SHIM_NAME
            return Layout(
                agent=agent,
                scope=scope,
                base=base,
                shim=shim,
                hooks_file=base / "hooks.json",
                skill_file=base / "skills" / SKILL_NAME / "SKILL.md",
                instructions_file=base / "AGENTS.md",
                writer_agent_file=None,
                shim_reference=f'"{shim}"',
                rules_file=base / "rules" / "hypermemory.rules",
            )
        root = git_root(cwd or Path.cwd())
        shim = root / ".codex" / "hooks" / "hypermemory" / SHIM_NAME
        return Layout(
            agent=agent,
            scope=scope,
            base=root,
            shim=shim,
            hooks_file=root / ".codex" / "hooks.json",
            skill_file=root / ".agents" / "skills" / SKILL_NAME / "SKILL.md",
            instructions_file=root / "AGENTS.md",
            writer_agent_file=None,
            shim_reference=f'"{shim}"',
            rules_file=root / ".codex" / "rules" / "hypermemory.rules",
        )
    raise SetupError(f"unknown agent {agent!r}; expected claude or codex")
