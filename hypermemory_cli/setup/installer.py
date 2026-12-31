"""`hm setup` and `hm uninstall`: the shared hook installer (Claude Code, Codex) and the per-agent dispatch."""

from __future__ import annotations

import os
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import __version__
from ..config import Config
from . import agents, api, cloud, content, manifest
from . import skill as skill_cache
from .fileops import (
    add_allow_rules,
    add_hook_group,
    atomic_write,
    deny_server,
    has_block,
    missing_parents,
    name_hook,
    read_json_object,
    remove_allow_rules,
    remove_hook_command,
    sha256_file,
    sha256_text,
    undeny_server,
    with_block,
    without_block,
    write_json_object,
)
from .paths import Layout, SetupError, git_root, hook_state_dir, layout, skill_cache_path

SKILL_TIMEOUT = 20.0


@dataclass
class Report:
    lines: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def add(self, line: str) -> None:
        self.lines.append(line)


def _entry_for(data: dict[str, Any], lay: Layout) -> dict[str, Any]:
    entry = data["installs"].get(lay.key)
    if entry is None:
        entry = {"agent": lay.agent, "scope": lay.scope, "base": str(lay.base), "files": {}, "dirs": []}
    return entry


def _write_owned_file(entry: dict[str, Any], path: Path, text: str, *, mode: int, dry_run: bool) -> str:
    owned = str(path) in entry["files"]
    if path.exists():
        current = path.read_text(encoding="utf-8")
        if current == text:
            if not owned:
                return f"ok      {path} (already present, not created by hm setup; left unrecorded)"
            return f"ok      {path} (unchanged)"
        if not owned:
            raise SetupError(f"{path} already exists and was not written by hm setup; move it aside and rerun")
        verb = "update "
    else:
        verb = "create "
    if not dry_run:
        new_dirs = [str(d) for d in missing_parents(path)]
        atomic_write(path, text, mode=mode)
        entry["files"][str(path)] = {"sha256": sha256_text(text)}
        entry["dirs"] = sorted(set(entry["dirs"]) | set(new_dirs))
    return f"{verb} {path}"


_WHERE_BLOCKED = {"user": "on this computer only", "project": "in this repository on your computers"}


def _block_connector(data: dict[str, Any], lay: Layout, ours: list[str]) -> tuple[list[str], bool]:
    """Keep the terminal and IDEs from loading HyperMemory's connector: (addresses setup added, changed).

    Claude Code reads this list from the user settings and not from a repository's, so a project setup has
    only the PreToolUse hook. An entry the person already had is not recorded, so uninstall keeps it.
    """
    if lay.scope != "user":
        return ours, False
    url = cloud.connector_url()
    changed = False
    # hm was pointed at another server since the last setup: that entry blocks nothing of ours any more.
    for old in [address for address in ours if address != url]:
        changed |= undeny_server(data, old)
    kept = [address for address in ours if address == url]
    if deny_server(data, url, lay.hooks_file):
        changed = True
        kept = [url]
    return kept, changed


def _install_hooks(entry: dict[str, Any], lay: Layout, *, dry_run: bool) -> list[str]:
    data = read_json_object(lay.hooks_file)
    created = data is None
    data = {} if data is None else data
    previous = entry.get("hooks") or {}
    changed = False
    # A shim reference that moved (e.g. a different CLAUDE_CONFIG_DIR) leaves stale commands; drop them.
    for event, command in (previous.get("commands") or {}).items():
        if command != lay.hook_command(content.EVENT_ARG[event]):
            changed |= remove_hook_command(data, event, command)
    commands = {}
    lines = []
    for event in content.HOOK_EVENTS[lay.agent]:
        command = lay.hook_command(content.EVENT_ARG[event])
        commands[event] = command
        group = content.hook_group(lay.agent, event, command)
        added = add_hook_group(data, event, group, lay.hooks_file)
        named = name_hook(data, event, group)
        changed |= added or named
        verb = "add    " if added else "update " if named else "ok     "
        lines.append(f"{verb} {lay.hooks_file} hooks.{event}: {command}")
    allowed = list(previous.get("allow", []))
    if lay.agent == "claude":
        added_rules = add_allow_rules(data, content.CLAUDE_ALLOW, lay.hooks_file)
        changed |= bool(added_rules)
        # Only the rules setup added are recorded, so uninstall keeps those the user had.
        allowed += [rule for rule in added_rules if rule not in allowed]
        lines += [f"allow   {lay.hooks_file} permissions.allow: {rule}" for rule in added_rules]
    denied = list(previous.get("denied", []))
    if lay.agent == "claude":
        denied, blocked = _block_connector(data, lay, denied)
        changed |= blocked
        lines.append(
            f"block   HyperMemory's connector on your Claude account, {_WHERE_BLOCKED[lay.scope]}: hm does its job "
            "here, and with both your memory would be searched and saved twice. Claude's cloud sessions keep it"
        )
    if changed and not dry_run:
        if created:
            entry["dirs"] = sorted(set(entry["dirs"]) | {str(d) for d in missing_parents(lay.hooks_file)})
        write_json_object(lay.hooks_file, data)
    if not dry_run:
        entry["hooks"] = {
            "path": str(lay.hooks_file),
            "created_file": previous.get("created_file", created),
            "commands": commands,
            "allow": allowed,
            "denied": denied,
        }
    return lines


def _install_block(entry: dict[str, Any], lay: Layout, *, dry_run: bool) -> str:
    path = lay.instructions_file
    exists = path.exists()
    text = path.read_text(encoding="utf-8") if exists else ""
    updated = with_block(text, content.instructions_block(lay.agent))
    previous = entry.get("block") or {}
    if updated == text:
        line = f"ok      {path} (HyperMemory block current)"
    else:
        line = f"{'update ' if has_block(text) else 'insert '} HyperMemory block in {path}"
        if not dry_run:
            if not exists:
                entry["dirs"] = sorted(set(entry["dirs"]) | {str(d) for d in missing_parents(path)})
            atomic_write(path, updated)
    if not dry_run:
        entry["block"] = {"path": str(path), "created_file": previous.get("created_file", not exists)}
    return line


def _skill_text(cfg: Any, report: Report, *, dry_run: bool) -> str:
    """The skill to install: the bundled one, or the server's when the server has a newer version."""
    if dry_run:
        current = skill_cache.effective()
        report.add(
            f"check   {cfg.api_url} for a skill newer than v{current['version']} ({current['source']} copy today)"
        )
        return current["content"]
    try:
        current, outcome = skill_cache.refresh(cfg, timeout=SKILL_TIMEOUT)
    except api.ApiError as exc:
        current = skill_cache.effective()
        report.warnings.append(
            f"could not ask the server for a newer hypermemory-cli skill ({exc}); "
            f"installed the {current['source']} skill v{current['version']}"
        )
        return current["content"]
    report.add(f"skill   {outcome}")
    return current["content"]


def _trust_notes(report: Report, lay: Layout) -> None:
    """What next_steps.py does not say, because it is only about one project."""
    if lay.agent == "codex" and lay.scope == "project":
        report.warnings.append(f"Codex loads {lay.base}/.codex only when that project is trusted.")


def _check_prerequisites(agent: str, report: Report) -> Config:
    """The credentials to install with. Refuses, saying how to fix it, where every turn would fail."""
    if shutil.which("hm") is None:
        raise SetupError(
            "the `hm` command is not on your PATH, so the agent could not run it. Add it with "
            "`pipx ensurepath` (installed with pipx) or `uv tool update-shell` (installed with uv), open a "
            "new terminal and rerun hm setup"
        )
    cfg, problem = api.load_credentials()
    if cfg is None:
        raise SetupError(f"{problem}; the installed hooks recall from your account with these credentials")
    if agents.get(agent).detect() is None:
        report.warnings.append(f"{agents.get(agent).not_detected()}. Install it, then it uses this setup.")
    return cfg


def install(agent: str, scope: str, *, cwd: Path, hooks: bool = True, dry_run: bool = False) -> Report:
    spec = agents.get(agent)
    module = spec.implementation()
    if module is not None:
        return module.install(scope, cwd=cwd, hooks=hooks, dry_run=dry_run)
    report = Report()
    lay = layout(agent, scope, cwd)
    cfg = _check_prerequisites(agent, report)
    skill_text = _skill_text(cfg, report, dry_run=dry_run)

    data = manifest.load()
    entry = _entry_for(data, lay)
    if hooks:
        report.add(_write_owned_file(entry, lay.shim, content.shim_script(), mode=0o755, dry_run=dry_run))
        report.lines.extend(_install_hooks(entry, lay, dry_run=dry_run))
    else:
        report.add("skip    hooks (--no-hooks)")
    report.add(_write_owned_file(entry, lay.skill_file, skill_text, mode=0o644, dry_run=dry_run))
    if lay.rules_file is not None:
        report.add(_write_owned_file(entry, lay.rules_file, content.codex_rules(), mode=0o644, dry_run=dry_run))
    if lay.writer_agent_file is not None:
        writer = content.writer_agent()
        report.add(_write_owned_file(entry, lay.writer_agent_file, writer, mode=0o644, dry_run=dry_run))
    report.add(_install_block(entry, lay, dry_run=dry_run))

    if dry_run:
        report.add("dry run: nothing was written")
        return report
    entry["hm_version"] = __version__
    entry["installed_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    data["installs"][lay.key] = entry
    manifest.save(data)
    report.add(f"record  {lay.key} in {manifest.manifest_path()}")
    if hooks:
        _trust_notes(report, lay)
    return report


def _uninstall_hooks(hooks: dict[str, Any], report: Report, *, dry_run: bool) -> None:
    path = Path(hooks["path"])
    data = read_json_object(path)
    if data is None:
        return
    changed = False
    for event, command in hooks["commands"].items():
        if remove_hook_command(data, event, command):
            changed = True
            report.add(f"remove  {path} hooks.{event}: {command}")
    for rule in remove_allow_rules(data, hooks.get("allow", [])):
        changed = True
        report.add(f"remove  {path} permissions.allow: {rule}")
    for url in hooks.get("denied", []):
        if undeny_server(data, url):
            changed = True
            report.add(f"remove  {path} deniedMcpServers: {url}")
    if not changed or dry_run:
        return
    if hooks.get("created_file") and not data:
        path.unlink()
        report.add(f"delete  {path} (created by hm setup, now empty)")
    else:
        write_json_object(path, data)


def _uninstall_block(block: dict[str, Any], report: Report, *, dry_run: bool) -> None:
    path = Path(block["path"])
    if not path.exists():
        return
    text = path.read_text(encoding="utf-8")
    stripped = without_block(text)
    if stripped == text:
        return
    report.add(f"remove  HyperMemory block from {path}")
    if dry_run:
        return
    if block.get("created_file") and not stripped.strip():
        path.unlink()
        report.add(f"delete  {path} (created by hm setup, now empty)")
    else:
        atomic_write(path, stripped)


def _uninstall_files(files: dict[str, Any], report: Report, *, dry_run: bool) -> None:
    for name, record in files.items():
        path = Path(name)
        if not path.exists():
            continue
        if sha256_file(path) != record["sha256"]:
            report.warnings.append(f"kept {path}: it changed after hm setup wrote it")
            continue
        report.add(f"delete  {path}")
        if not dry_run:
            path.unlink()


def _remove_empty_dirs(dirs: list[str], report: Report) -> None:
    for name in sorted(dirs, key=lambda d: len(Path(d).parts), reverse=True):
        path = Path(name)
        if path.is_dir() and not any(path.iterdir()):
            path.rmdir()
            report.add(f"rmdir   {path}")


def _uninstall_entry(entry: dict[str, Any], report: Report, *, dry_run: bool) -> None:
    if entry.get("hooks"):
        _uninstall_hooks(entry["hooks"], report, dry_run=dry_run)
    if entry.get("block"):
        _uninstall_block(entry["block"], report, dry_run=dry_run)
    _uninstall_files(entry.get("files", {}), report, dry_run=dry_run)
    if not dry_run:
        _remove_empty_dirs(entry.get("dirs", []), report)


def _remove_runtime_state(data: dict[str, Any], agent: str, report: Report) -> None:
    state = hook_state_dir(agent)
    if not manifest.installs_for(data, agent) and state.exists():
        shutil.rmtree(state)
        report.add(f"delete  {state} (hook turn counters)")
        if not any(state.parent.iterdir()):
            state.parent.rmdir()
    cache = skill_cache_path()
    if not data["installs"] and cache.exists():
        cache.unlink()
        report.add(f"delete  {cache}")
        if not any(cache.parent.iterdir()):
            cache.parent.rmdir()


def uninstall(agent: str, *, scope: str | None, cwd: Path, dry_run: bool = False) -> Report:
    module = agents.get(agent).implementation()
    if module is not None:
        return module.uninstall(scope=scope, cwd=cwd, dry_run=dry_run)
    return uninstall_recorded(agent, scope=scope, cwd=cwd, dry_run=dry_run, remove_entry=_uninstall_entry)


def uninstall_recorded(
    agent: str,
    *,
    scope: str | None,
    cwd: Path,
    dry_run: bool,
    remove_entry: Callable[..., None],
) -> Report:
    """Reverse every manifest entry of `agent` (in `scope`, and for project scope this repo) with `remove_entry`."""
    report = Report()
    data = manifest.load()
    targets = manifest.installs_for(data, agent)
    if scope is not None:
        targets = {k: v for k, v in targets.items() if v["scope"] == scope}
        if scope == "project":
            root = str(git_root(cwd))
            targets = {k: v for k, v in targets.items() if v["base"] == root}
    if not targets:
        report.add(f"nothing recorded for {agent}{f' ({scope} scope)' if scope else ''}; nothing to remove")
        return report
    for key, entry in targets.items():
        report.add(f"uninstall {key}")
        remove_entry(entry, report, dry_run=dry_run)
        if not dry_run:
            del data["installs"][key]
    if dry_run:
        report.add("dry run: nothing was changed")
        return report
    _remove_runtime_state(data, agent, report)
    manifest.save(data)
    return report
