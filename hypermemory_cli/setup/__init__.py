"""Native agent wiring for the hm CLI: `hm setup`, `hm uninstall`, `hm doctor`, `hm hook`.

In CLI mode the `hm` command is how coding agents talk to HyperMemory. Setup installs
each agent's integration (lifecycle hooks through a stable shell shim, or a memory
provider plugin), the hypermemory-cli skill and the agent's instruction block. Every
write is recorded in a manifest so `hm uninstall` removes exactly what setup added.

The supported agents are listed once, in `agents.REGISTRY`.
"""

from __future__ import annotations

from .agents import REGISTRY

AGENTS = tuple(REGISTRY)
# Agents whose lifecycle hooks run `hm hook <event> --agent <name>`.
HOOK_AGENTS = tuple(name for name, spec in REGISTRY.items() if spec.hook_module)
SCOPES = ("user", "project")
