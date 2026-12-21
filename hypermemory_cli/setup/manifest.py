"""The setup manifest: the exact record of what `hm setup` wrote, so uninstall can reverse it."""

from __future__ import annotations

import json
from typing import Any

from .fileops import atomic_write
from .paths import SetupError, manifest_path

VERSION = 1


def load() -> dict[str, Any]:
    path = manifest_path()
    if not path.exists():
        return {"version": VERSION, "installs": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise SetupError(f"{path} is not valid JSON ({exc}); it records what hm setup installed") from exc
    if not isinstance(data, dict) or not isinstance(data.get("installs"), dict):
        raise SetupError(f"{path} is not an hm setup manifest")
    return data


def save(data: dict[str, Any]) -> None:
    path = manifest_path()
    if data["installs"]:
        atomic_write(path, json.dumps(data, indent=2, sort_keys=True) + "\n")
    elif path.exists():
        path.unlink()


def installs_for(data: dict[str, Any], agent: str) -> dict[str, dict[str, Any]]:
    return {key: entry for key, entry in data["installs"].items() if entry.get("agent") == agent}
