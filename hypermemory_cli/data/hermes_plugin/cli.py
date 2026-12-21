"""`hermes hypermemory status|selftest`: inspect the HyperMemory provider from inside Hermes.

Hermes registers these commands only while hypermemory is the active memory.provider.
`hm doctor` runs `hermes hypermemory selftest --json` to prove that this Hermes
interpreter loads the provider and that the provider reaches HyperMemory through hm.
This module is self-contained: Hermes imports it before the provider package itself.
"""

from __future__ import annotations

import json
import sys
from typing import Any

PROVIDER_NAME = "hypermemory"


def _load_provider() -> Any:
    from plugins.memory import load_memory_provider

    provider = load_memory_provider(PROVIDER_NAME)
    if provider is None:
        raise RuntimeError(f"Hermes could not load the {PROVIDER_NAME!r} memory provider")
    return provider


def _active_provider() -> str:
    from hermes_cli.config import load_config

    memory = load_config().get("memory")
    return str(memory.get("provider") or "") if isinstance(memory, dict) else ""


def _status() -> dict[str, Any]:
    provider = _load_provider()
    return {
        "provider": PROVIDER_NAME,
        "active": _active_provider() == PROVIDER_NAME,
        "available": bool(provider.is_available()),
        "module": type(provider).__module__,
        "python": sys.executable,
    }


def _selftest() -> dict[str, Any]:
    status = _status()
    result = {**status, **_load_provider().self_test()}
    result["ok"] = bool(result.get("ok") and status["active"] and status["available"])
    return result


def hypermemory_command(args: Any) -> None:
    sub = getattr(args, "hypermemory_command", None) or "status"
    try:
        result = _selftest() if sub == "selftest" else _status()
    except Exception as exc:  # report, never a traceback: hm doctor parses this output
        result = {"provider": PROVIDER_NAME, "ok": False, "error": f"{type(exc).__name__}: {exc}"}
    if getattr(args, "json", False):
        print(json.dumps(result))
    else:
        for key, value in result.items():
            print(f"{key}: {value}")
    if sub == "selftest" and not result.get("ok"):
        sys.exit(1)


def register_cli(subparser: Any) -> None:
    subs = subparser.add_subparsers(dest="hypermemory_command")
    for name, text in (
        ("status", "Show whether the HyperMemory provider is active and available"),
        ("selftest", "Load the provider in this Hermes and run one read-only recall through hm"),
    ):
        sub = subs.add_parser(name, help=text)
        sub.add_argument("--json", action="store_true", help="Print one JSON object")
    subparser.set_defaults(func=hypermemory_command)
