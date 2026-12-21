"""Output rendering: human (default) or machine (`--json`).

Human mode pretty-prints server JSON (syntax-highlighted on a terminal,
indented plain JSON when piped) and writes errors and progress as readable
text on stderr.

JSON mode (`hm --json ...` or `--json` anywhere on the command line) writes
the server's JSON answer as one compact line on stdout, writes errors as one
JSON object on stderr, and suppresses progress messages.
"""

from __future__ import annotations

import json
import sys
from typing import Any

from rich.console import Console
from rich.markup import escape

from .errors import HyperMemoryError

_state = {"json": False}


def set_json_mode(enabled: bool) -> None:
    _state["json"] = enabled


def json_mode() -> bool:
    return _state["json"]


def emit(data: Any) -> None:
    """Write a command's result to stdout."""
    if json_mode():
        sys.stdout.write(json.dumps(data, separators=(",", ":")) + "\n")
        sys.stdout.flush()
        return
    if sys.stdout.isatty():
        Console().print_json(data=data)
        return
    print(json.dumps(data, indent=2))


def info(message: str) -> None:
    """A human progress/status line on stderr; silent in JSON mode."""
    if not json_mode():
        Console(stderr=True).print(message)


def emit_error(error: HyperMemoryError) -> None:
    """Write an error to stderr in the active output mode."""
    if json_mode():
        sys.stderr.write(json.dumps(error.to_json(), separators=(",", ":")) + "\n")
        sys.stderr.flush()
        return
    prefix = f"Error ({error.status})" if error.status is not None else "Error"
    Console(stderr=True, highlight=False).print(f"[red]{prefix}:[/red] {escape(error.message)}", markup=True)


def emit_usage_error(message: str, exit_code: int) -> None:
    """A command-line usage error as JSON on stderr (JSON mode only)."""
    payload = {"error": "usage_error", "detail": message, "exit_code": exit_code}
    sys.stderr.write(json.dumps(payload, separators=(",", ":")) + "\n")
    sys.stderr.flush()
