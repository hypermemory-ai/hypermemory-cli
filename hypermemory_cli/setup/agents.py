"""The agents `hm setup` supports, in one registry.

Each entry says how to find the agent on this machine, which install scopes it has, and
which module wires it up. An entry with `module=None` uses the shared hook installer in
installer.py with the paths from paths.layout(). An entry with its own module (relative
to this package) implements:

    install(scope, *, cwd, hooks, dry_run) -> installer.Report
    uninstall(*, scope, cwd, dry_run) -> installer.Report     (scope None: every recorded install)
    doctor_checks(entry) -> list[doctor.Check]                 (one manifest entry)

`hook_module` names the module that runs `hm hook <event> --agent <name>`: it defines
EVENT_NAMES and run(event, agent, stdin_text). Agents without lifecycle hooks leave it None.

Adding an agent is its module plus one AgentSpec in REGISTRY.
"""

from __future__ import annotations

import importlib
import os
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

from . import paths
from .paths import SetupError


def _hermes_home() -> Path:
    from .hermes import hermes_home

    return hermes_home()


def _kimi_home() -> Path:
    configured = os.environ.get("KIMI_CODE_HOME")
    return Path(configured).expanduser() if configured else Path.home() / ".kimi-code"


def _openclaw_home() -> Path:
    from .openclaw import state_dir

    return state_dir()


@dataclass(frozen=True)
class AgentSpec:
    name: str  # the `hm setup` target and the manifest's "agent"
    title: str
    binary: str  # the agent's executable on PATH
    home: Callable[[], Path]  # the agent's config/home directory
    scopes: tuple[str, ...] = ("user", "project")
    scope_reason: str = ""  # why a scope is missing, for the message
    hooks_required: bool = False  # True when --no-hooks would leave nothing to install
    module: str | None = None  # own install/uninstall/doctor_checks; None = the shared hook installer
    hook_module: str | None = None  # the `hm hook --agent <name>` runtime; None = no hooks

    def detect(self) -> str | None:
        """Why this agent counts as present on this machine, or None when it does not."""
        found = shutil.which(self.binary)
        if found:
            return f"`{self.binary}` on PATH ({found})"
        home = self.home()
        if home.is_dir():
            return f"{home} exists"
        return None

    def not_detected(self) -> str:
        return f"not detected: no `{self.binary}` on PATH and no {self.home()}"

    def unsupported(self, scope: str, *, hooks: bool) -> str | None:
        """Why this agent cannot be set up with these options, or None when it can."""
        if os.name == "nt" and self.name == "kimi":
            return "Kimi integration is not supported on native Windows"
        if scope not in self.scopes:
            only = " or ".join(self.scopes)
            reason = f" ({self.scope_reason})" if self.scope_reason else ""
            return f"{self.title} supports only {only} scope{reason}; rerun it with --scope {self.scopes[0]}"
        if not hooks and self.hooks_required:
            return f"--no-hooks does not apply to {self.title}: its integration is the hook or plugin itself"
        return None

    def implementation(self) -> ModuleType | None:
        return importlib.import_module(self.module, __package__) if self.module else None

    def hook_runtime(self) -> ModuleType | None:
        return importlib.import_module(self.hook_module, __package__) if self.hook_module else None


REGISTRY: dict[str, AgentSpec] = {
    spec.name: spec
    for spec in (
        AgentSpec(
            name="claude",
            title="Claude Code",
            binary="claude",
            home=paths.claude_dir,
            hook_module=".hooks",
        ),
        AgentSpec(
            name="codex",
            title="Codex",
            binary="codex",
            home=paths.codex_home,
            hook_module=".hooks",
        ),
        AgentSpec(
            name="hermes",
            title="Hermes Agent",
            binary="hermes",
            home=_hermes_home,
            scopes=("user",),
            scope_reason="its plugins live in $HERMES_HOME",
            hooks_required=True,
            module=".hermes",
        ),
        AgentSpec(
            name="kimi",
            title="Kimi Code",
            binary="kimi",
            home=_kimi_home,
            module=".kimi",
            hook_module=".kimi",
        ),
        AgentSpec(
            name="openclaw",
            title="OpenClaw",
            binary="openclaw",
            home=_openclaw_home,
            module=".openclaw",
        ),
    )
}


def get(name: str) -> AgentSpec:
    spec = REGISTRY.get(name)
    if spec is None:
        raise SetupError(f"unknown agent {name!r}; expected one of {', '.join(REGISTRY)}")
    return spec


def titles(names: list[str]) -> str:
    """The agents as people know them: Claude Code, Codex and Hermes Agent."""
    known = [REGISTRY[name].title if name in REGISTRY else name for name in names]
    return " and ".join(filter(None, [", ".join(known[:-1]), *known[-1:]]))
