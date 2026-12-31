"""File edits that preserve everything setup does not own."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from .paths import SetupError

BLOCK_BEGIN = "<!-- BEGIN hypermemory (managed by `hm setup`; `hm uninstall` removes this block) -->"
BLOCK_END = "<!-- END hypermemory -->"


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def missing_parents(path: Path) -> list[Path]:
    """Directories that writing `path` would create, outermost first."""
    missing = []
    parent = path.parent
    while not parent.exists():
        missing.append(parent)
        parent = parent.parent
    return list(reversed(missing))


def atomic_write(path: Path, text: str, *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_mode = path.stat().st_mode & 0o777 if path.exists() else None
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        final_mode = mode if mode is not None else existing_mode
        if final_mode is not None:
            os.chmod(tmp, final_mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# ── JSON hook configuration ({"hooks": {Event: [group, ...]}}) ──────────────


def read_json_object(path: Path) -> dict[str, Any] | None:
    """The parsed object, None when the file does not exist; refuses to guess at broken files."""
    if not path.exists():
        return None
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise SetupError(f"{path} is not valid JSON ({exc}); fix it before running hm setup") from exc
    if not isinstance(data, dict):
        raise SetupError(f"{path} must contain a JSON object")
    return data


def write_json_object(path: Path, data: dict[str, Any]) -> None:
    atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _event_groups(data: dict[str, Any], event: str, path: Path) -> list[Any]:
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise SetupError(f'{path}: "hooks" must be an object')
    groups = hooks.setdefault(event, [])
    if not isinstance(groups, list):
        raise SetupError(f'{path}: "hooks.{event}" must be a list')
    return groups


def handler_commands(data: dict[str, Any], event: str) -> list[str]:
    hooks = data.get("hooks")
    groups = hooks.get(event) if isinstance(hooks, dict) else None
    commands = []
    for group in groups if isinstance(groups, list) else []:
        handlers = group.get("hooks") if isinstance(group, dict) else None
        commands.extend(
            handler["command"]
            for handler in (handlers if isinstance(handlers, list) else [])
            if isinstance(handler, dict) and isinstance(handler.get("command"), str)
        )
    return commands


def add_hook_group(data: dict[str, Any], event: str, group: dict[str, Any], path: Path) -> bool:
    """Append our group unless a handler with the same command is already there."""
    command = group["hooks"][0]["command"]
    if command in handler_commands(data, event):
        return False
    _event_groups(data, event, path).append(group)
    return True


def name_hook(data: dict[str, Any], event: str, group: dict[str, Any]) -> bool:
    """Give our handler the name it has in `group`, when an older hm installed it without one."""
    ours = group["hooks"][0]
    name = ours.get("statusMessage")
    position = hook_group_index(data, event, ours["command"])
    if name is None or position is None:
        return False
    handler = data["hooks"][event][position[0]]["hooks"][position[1]]
    if handler.get("statusMessage") == name:
        return False
    handler["statusMessage"] = name
    return True


def remove_hook_command(data: dict[str, Any], event: str, command: str) -> bool:
    """Drop handlers running `command`; drop only the groups and keys this leaves empty."""
    hooks = data.get("hooks")
    if not isinstance(hooks, dict) or not isinstance(hooks.get(event), list):
        return False
    removed = False
    kept_groups = []
    for group in hooks[event]:
        handlers = group.get("hooks") if isinstance(group, dict) else None
        if not isinstance(handlers, list):
            kept_groups.append(group)
            continue
        kept = [h for h in handlers if not (isinstance(h, dict) and h.get("command") == command)]
        if len(kept) != len(handlers):
            removed = True
            if not kept:
                continue
            group = {**group, "hooks": kept}
        kept_groups.append(group)
    if not removed:
        return False
    if kept_groups:
        hooks[event] = kept_groups
    else:
        del hooks[event]
    if not hooks:
        del data["hooks"]
    return True


# ── Allowed commands in Claude Code's settings ({"permissions": {"allow": [...]}}) ──


def _allow_rules(data: dict[str, Any], path: Path) -> list[Any]:
    permissions = data.setdefault("permissions", {})
    if not isinstance(permissions, dict):
        raise SetupError(f'{path}: "permissions" must be an object')
    rules = permissions.setdefault("allow", [])
    if not isinstance(rules, list):
        raise SetupError(f'{path}: "permissions.allow" must be a list')
    return rules


def add_allow_rules(data: dict[str, Any], rules: tuple[str, ...], path: Path) -> list[str]:
    """Append the rules that are not there yet; returns those."""
    present = _allow_rules(data, path)
    added = [rule for rule in rules if rule not in present]
    present.extend(added)
    return added


def remove_allow_rules(data: dict[str, Any], rules: list[str]) -> list[str]:
    """Drop `rules`, and the keys this leaves empty; returns those that were there."""
    permissions = data.get("permissions")
    present = permissions.get("allow") if isinstance(permissions, dict) else None
    if not isinstance(present, list):
        return []
    removed = [rule for rule in rules if rule in present]
    if not removed:
        return []
    permissions["allow"] = [rule for rule in present if rule not in removed]
    if not permissions["allow"]:
        del permissions["allow"]
    if not permissions:
        del data["permissions"]
    return removed


# ── Blocked MCP servers in Claude Code's settings ({"deniedMcpServers": [{"serverUrl": ...}]}) ──


def denies_server(data: dict[str, Any], url: str) -> bool:
    """Whether an entry for exactly this address is there."""
    denied = data.get("deniedMcpServers")
    return isinstance(denied, list) and {"serverUrl": url} in denied


def deny_server(data: dict[str, Any], url: str, path: Path) -> bool:
    """Block the server at this address; False when that entry was already there."""
    if denies_server(data, url):
        return False
    denied = data.setdefault("deniedMcpServers", [])
    if not isinstance(denied, list):
        raise SetupError(f'{path}: "deniedMcpServers" must be a list')
    denied.append({"serverUrl": url})
    return True


def undeny_server(data: dict[str, Any], url: str) -> bool:
    """Drop the entry for this address, and the list when that leaves it empty; False when it was not there."""
    if not denies_server(data, url):
        return False
    data["deniedMcpServers"].remove({"serverUrl": url})
    if not data["deniedMcpServers"]:
        del data["deniedMcpServers"]
    return True


def hook_group_index(data: dict[str, Any], event: str, command: str) -> tuple[int, int] | None:
    """(group index, handler index) of `command` under `event`, as Codex numbers hook trust keys."""
    hooks = data.get("hooks")
    groups = hooks.get(event) if isinstance(hooks, dict) else None
    for gi, group in enumerate(groups if isinstance(groups, list) else []):
        handlers = group.get("hooks") if isinstance(group, dict) else None
        for hi, handler in enumerate(handlers if isinstance(handlers, list) else []):
            if isinstance(handler, dict) and handler.get("command") == command:
                return gi, hi
    return None


# ── Marked instruction block in CLAUDE.md / AGENTS.md ───────────────────────


def _block_span(text: str) -> tuple[int, int] | None:
    start = text.find(BLOCK_BEGIN)
    if start < 0:
        return None
    end = text.find(BLOCK_END, start)
    if end < 0:
        raise SetupError("found the HyperMemory BEGIN marker without its END marker; fix the file by hand")
    return start, end + len(BLOCK_END)


def with_block(text: str, body: str) -> str:
    block = f"{BLOCK_BEGIN}\n{body.strip()}\n{BLOCK_END}"
    span = _block_span(text)
    if span is not None:
        return text[: span[0]] + block + text[span[1] :]
    if not text.strip():
        return block + "\n"
    return text.rstrip("\n") + "\n\n" + block + "\n"


def without_block(text: str) -> str:
    span = _block_span(text)
    if span is None:
        return text
    before, after = text[: span[0]], text[span[1] :]
    if not before.strip():
        return after.lstrip("\n")
    if after.strip():
        return before.rstrip("\n") + "\n\n" + after.lstrip("\n")
    return before.rstrip("\n") + "\n"


def has_block(text: str) -> bool:
    return BLOCK_BEGIN in text and BLOCK_END in text
