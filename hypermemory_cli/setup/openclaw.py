"""`hm setup openclaw`, `hm uninstall openclaw` and the OpenClaw checks of `hm doctor`.

OpenClaw has no shell-command hooks for the model turn. Its typed plugin hooks are the
documented way to change a turn (docs.openclaw.ai/plugins/hooks), so setup installs a
small native plugin, `hypermemory-cli` (data/openclaw/hypermemory-cli), that runs the
hm CLI as a subprocess:

- before_prompt_build: `hm --json recall` on the current request, injected above it
  (prependContext), plus protocol.md in the system prompt (appendSystemContext).
- agent_end: `hm --json timeline-write` and `hm --json hm_tokens` for every finished turn.

Setup writes, and records in the setup manifest:
- the plugin files (user scope: <hm config>/openclaw/hypermemory-cli, selected through
  plugins.load.paths; project scope: <repo>/.openclaw/extensions/hypermemory-cli, OpenClaw's
  workspace plugin root);
- openclaw.json: plugins.entries.hypermemory-cli (enabled, hooks.allowConversationAccess,
  config.hmPath, config.stateDir), the user-scope plugins.load.paths item, and the plugin
  id in plugins.allow when that allowlist is already restrictive;
- the hypermemory-cli skill (user: <state dir>/skills, project: <repo>/skills);
- user scope only: the HyperMemory block in the agent workspace's AGENTS.md, when that
  file exists (OpenClaw seeds it; creating it would stop `openclaw setup` from seeding it).

Uninstall restores every recorded openclaw.json value and removes the recorded items.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
import time
from importlib import resources
from pathlib import Path
from typing import Any

from .. import __version__
from . import api, manifest
from .doctor import Check
from .fileops import (
    BLOCK_BEGIN,
    atomic_write,
    has_block,
    missing_parents,
    sha256_file,
    with_block,
)
from .installer import (
    Report,
    _entry_for,
    _remove_runtime_state,
    _skill_text,
    _uninstall_entry,
    _write_owned_file,
)
from .paths import SKILL_NAME, Layout, SetupError, git_root, hm_config_dir, hook_state_dir

AGENT = "openclaw"
PLUGIN_ID = "hypermemory-cli"
PLUGIN_FILES = ("openclaw.plugin.json", "package.json", "index.js", "protocol.md")
HOOKS = ("before_prompt_build", "agent_end")
INSPECT_TIMEOUT = 90.0
SELF_TEST_TIMEOUT = 30.0

# ── Where OpenClaw keeps things (docs.openclaw.ai/help/environment) ──────────


def _env_path(name: str) -> Path | None:
    value = os.environ.get(name, "").strip()
    if not value or value in ("undefined", "null"):
        return None
    return Path(value).expanduser()


def openclaw_home() -> Path:
    """OPENCLAW_HOME replaces the home directory for OpenClaw's path defaults."""
    return _env_path("OPENCLAW_HOME") or Path.home()


def state_dir() -> Path:
    return _env_path("OPENCLAW_STATE_DIR") or openclaw_home() / ".openclaw"


def config_path() -> Path:
    return _env_path("OPENCLAW_CONFIG_PATH") or state_dir() / "openclaw.json"


def workspace_dir(config: dict[str, Any]) -> Path:
    """The default agent workspace: OPENCLAW_WORKSPACE_DIR, agents.defaults.workspace, or <state>/workspace."""
    override = os.environ.get("OPENCLAW_WORKSPACE_DIR", "").strip()
    if override:
        return Path(override)  # OpenClaw does not expand ~ in this variable
    configured = _get(config, ("agents", "defaults", "workspace"))
    if isinstance(configured, str) and configured.strip():
        return Path(configured.strip()).expanduser()
    return state_dir() / "workspace"


def openclaw_detected() -> bool:
    return config_path().exists() or state_dir().is_dir() or shutil.which("openclaw") is not None


def hm_executable() -> Path:
    """Absolute path of the hm command running this setup (the plugin falls back to hm on PATH)."""
    candidates: list[Path] = []
    argv0 = Path(sys.argv[0]) if sys.argv and sys.argv[0] else None
    if argv0 is not None and argv0.name.lower() in ("hm", "hm.exe"):
        candidates.append(argv0)
    on_path = shutil.which("hm")
    if on_path:
        candidates.append(Path(on_path))
    candidates.append(Path(sys.executable).parent / ("hm.exe" if os.name == "nt" else "hm"))
    for candidate in candidates:
        path = Path(os.path.abspath(candidate))
        if path.is_file() and os.access(path, os.X_OK):
            return path
    raise SetupError("cannot find the hm executable (not on PATH, not next to this Python); reinstall hypermemory-cli")


def layout(scope: str, cwd: Path | None = None) -> tuple[Layout, Path]:
    """The (agent, scope) layout plus the plugin directory. Layout.hooks_file is openclaw.json."""
    if scope == "user":
        base = state_dir()
        plugin_dir = hm_config_dir() / "openclaw" / PLUGIN_ID
        skill_file = base / "skills" / SKILL_NAME / "SKILL.md"
        instructions = workspace_dir(_read_config(config_path(), strict=False) or {}) / "AGENTS.md"
    elif scope == "project":
        base = git_root(cwd or Path.cwd())
        plugin_dir = base / ".openclaw" / "extensions" / PLUGIN_ID
        skill_file = base / "skills" / SKILL_NAME / "SKILL.md"
        instructions = base / "AGENTS.md"
    else:
        raise SetupError(f"unknown scope {scope!r}; expected user or project")
    lay = Layout(
        agent=AGENT,
        scope=scope,
        base=base,
        shim=plugin_dir / "index.js",
        hooks_file=config_path(),
        skill_file=skill_file,
        instructions_file=instructions,
        writer_agent_file=None,
        shim_reference=str(plugin_dir),
    )
    return lay, plugin_dir


# ── openclaw.json ─────────────────────────────────────────────────────────────

_ABSENT = object()


def _read_config(path: Path, *, strict: bool = True) -> dict[str, Any] | None:
    """openclaw.json as a dict; None when missing. OpenClaw reads JSON5, hm setup edits strict JSON only."""
    if not path.exists():
        return None
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except ValueError as exc:
        if not strict:
            return None
        raise SetupError(
            f"{path} is not strict JSON ({exc}). OpenClaw also accepts JSON5 (comments, trailing commas, "
            "unquoted keys), which hm setup does not rewrite; remove that syntax, or let OpenClaw rewrite the "
            "file with `openclaw config set ...`, then rerun hm setup openclaw"
        ) from exc
    if not isinstance(data, dict):
        if not strict:
            return None
        raise SetupError(f"{path} must contain a JSON object")
    return data


def _get(data: Any, path: tuple[str, ...] | list[str], default: Any = None) -> Any:
    node = data
    for key in path:
        if not isinstance(node, dict) or key not in node:
            return default
        node = node[key]
    return node


def _container(data: dict[str, Any], path: list[str], created: list[list[str]], where: Path) -> dict[str, Any]:
    node = data
    for depth, key in enumerate(path):
        if key not in node:
            node[key] = {}
            created.append(path[: depth + 1])
        node = node[key]
        if not isinstance(node, dict):
            raise SetupError(f"{where}: {'.'.join(path[: depth + 1])} must be an object")
    return node


def _set(change: dict[str, Any], data: dict[str, Any], path: list[str], value: Any, where: Path) -> bool:
    """Set data[path] = value, recording the previous value the first time this path is changed."""
    parent = _container(data, path[:-1], change["created"], where)
    current = parent.get(path[-1], _ABSENT)
    if current == value:
        return False
    if not any(record["path"] == path for record in change["sets"]):
        record: dict[str, Any] = {"path": path}
        if current is not _ABSENT:
            record["previous"] = copy.deepcopy(current)
        change["sets"].append(record)
    parent[path[-1]] = value
    return True


def _add_item(change: dict[str, Any], data: dict[str, Any], path: list[str], item: str, where: Path) -> bool:
    parent = _container(data, path[:-1], change["created"], where)
    items = parent.get(path[-1])
    if items is None:
        parent[path[-1]] = items = []
        change["created"].append(path)
    if not isinstance(items, list):
        raise SetupError(f"{where}: {'.'.join(path)} must be a list")
    if item in items:
        return False
    items.append(item)
    change["items"].append({"path": path, "item": item})
    return True


def _plugin_policy(data: dict[str, Any], where: Path) -> None:
    plugins = data.get("plugins")
    if plugins is None:
        return
    if not isinstance(plugins, dict):
        raise SetupError(f"{where}: plugins must be an object")
    if plugins.get("enabled") is False:
        raise SetupError(
            f"{where} disables every plugin (plugins.enabled: false); the HyperMemory plugin could not run"
        )
    deny = plugins.get("deny")
    if isinstance(deny, list) and PLUGIN_ID in deny:
        raise SetupError(f"{where} denies the {PLUGIN_ID} plugin (plugins.deny); remove it from that list first")


def _config_changes(entry: dict[str, Any], lay: Layout, plugin_dir: Path, hm_path: Path, report: Report) -> bool:
    """Merge the plugin's settings into openclaw.json in memory; returns whether anything changed."""
    path = lay.hooks_file
    data = _read_config(path)
    created_file = data is None
    data = {} if data is None else data
    _plugin_policy(data, path)
    change = entry.get("openclaw_config") or {"path": str(path), "created_file": created_file}
    change.setdefault("sets", [])
    change.setdefault("items", [])
    change.setdefault("created", [])
    prefix = ["plugins", "entries", PLUGIN_ID]
    if _get(data, [*prefix, "hooks", "allowPromptInjection"]) is False:
        report.warnings.append(
            f"{path} sets plugins.entries.{PLUGIN_ID}.hooks.allowPromptInjection to false; recall injection stays off "
            "until you remove it"
        )
    changed = False
    settings = (
        ([*prefix, "enabled"], True),
        ([*prefix, "hooks", "allowConversationAccess"], True),
        ([*prefix, "config", "hmPath"], str(hm_path)),
        ([*prefix, "config", "stateDir"], str(hook_state_dir(AGENT))),
    )
    for key_path, value in settings:
        did = _set(change, data, key_path, value, path)
        changed |= did
        report.add(f"{'set    ' if did else 'ok     '} {path} {'.'.join(key_path)} = {json.dumps(value)}")
    if lay.scope == "user":
        did = _add_item(change, data, ["plugins", "load", "paths"], str(plugin_dir), path)
        changed |= did
        report.add(f"{'add    ' if did else 'ok     '} {path} plugins.load.paths: {plugin_dir}")
    allow = _get(data, ["plugins", "allow"])
    if isinstance(allow, list) and allow:
        did = _add_item(change, data, ["plugins", "allow"], PLUGIN_ID, path)
        changed |= did
        report.add(
            f"{'add    ' if did else 'ok     '} {path} plugins.allow: {PLUGIN_ID} (the allowlist is restrictive)"
        )
    entry["openclaw_config"] = change
    entry["_pending_config"] = data
    return changed


def _write_config(path: Path, data: dict[str, Any], *, created: bool) -> None:
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    if created:
        atomic_write(path, text, mode=0o600)
    else:
        atomic_write(path, text)


# ── setup ────────────────────────────────────────────────────────────────────


def _plugin_sources() -> dict[str, str]:
    root = resources.files("hypermemory_cli").joinpath("data", "openclaw", PLUGIN_ID)
    return {name: root.joinpath(name).read_text(encoding="utf-8") for name in PLUGIN_FILES}


def protocol_text() -> str:
    return _plugin_sources()["protocol.md"].strip()


def _install_block(entry: dict[str, Any], lay: Layout, report: Report, *, dry_run: bool) -> None:
    path = lay.instructions_file
    if lay.scope == "project":
        report.add(
            f"skip    {path} block: in a repository AGENTS.md is also Codex's file (hm setup codex owns that block); "
            "the plugin injects the same protocol into every OpenClaw turn"
        )
        return
    if not path.exists():
        report.add(f"skip    {path} block: the file does not exist yet")
        report.warnings.append(
            f"OpenClaw has not seeded {path} yet (run `openclaw setup`), so the HyperMemory block was not added; "
            "the plugin injects the protocol into every turn, and rerunning hm setup openclaw adds the block"
        )
        return
    text = path.read_text(encoding="utf-8")
    updated = with_block(text, protocol_text())
    if updated == text:
        report.add(f"ok      {path} (HyperMemory block current)")
    else:
        report.add(f"{'update ' if has_block(text) else 'insert '} HyperMemory block in {path}")
        if not dry_run:
            atomic_write(path, updated)
    if not dry_run:
        entry["block"] = {"path": str(path), "created_file": False}


def install(scope: str, *, cwd: Path, hooks: bool = True, dry_run: bool = False) -> Report:
    """Install the OpenClaw integration (`hm setup all` skips OpenClaw when it is not detected)."""
    if not openclaw_detected():
        raise SetupError(
            f"OpenClaw was not found ({config_path()} and {state_dir()} do not exist and `openclaw` is not on PATH); "
            "install OpenClaw and run `openclaw setup` first"
        )
    report = Report()
    lay, plugin_dir = layout(scope, cwd)
    cfg, problem = api.load_credentials()
    if cfg is None:
        raise SetupError(f"{problem}; the OpenClaw plugin recalls from your account with these credentials")
    skill_text = _skill_text(cfg, report, dry_run=dry_run)

    data = manifest.load()
    entry = _entry_for(data, lay)
    config_changed = False
    if hooks:
        hm_path = hm_executable()
        report.add(f"hm      {hm_path} (recorded as the plugin's hmPath; hm on PATH is the fallback)")
        # Merged in memory first: a config that blocks the plugin stops setup before any write.
        config_lines = Report()
        config_changed = _config_changes(entry, lay, plugin_dir, hm_path, config_lines)
        for name, text in _plugin_sources().items():
            report.add(_write_owned_file(entry, plugin_dir / name, text, mode=0o644, dry_run=dry_run))
        report.lines.extend(config_lines.lines)
        report.warnings.extend(config_lines.warnings)
    else:
        report.add("skip    plugin and openclaw.json (--no-hooks)")
    report.add(_write_owned_file(entry, lay.skill_file, skill_text, mode=0o644, dry_run=dry_run))
    _install_block(entry, lay, report, dry_run=dry_run)

    pending = entry.pop("_pending_config", None)
    if dry_run:
        report.add("dry run: nothing was written")
        return report
    if pending is not None and config_changed:
        _commit_config(entry, lay, pending)
    entry["plugin_dir"] = str(plugin_dir) if hooks else None
    entry["hm_version"] = __version__
    entry["installed_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    data["installs"][lay.key] = entry
    manifest.save(data)
    report.add(f"record  {lay.key} in {manifest.manifest_path()}")
    _runtime_notes(report, lay, hooks=hooks)
    return report


def _commit_config(entry: dict[str, Any], lay: Layout, pending: dict[str, Any]) -> None:
    created = entry["openclaw_config"]["created_file"]
    if created:
        entry["dirs"] = sorted(set(entry["dirs"]) | {str(d) for d in missing_parents(lay.hooks_file)})
    _write_config(lay.hooks_file, pending, created=created and not lay.hooks_file.exists())


def _runtime_notes(report: Report, lay: Layout, *, hooks: bool) -> None:
    if hooks:
        report.warnings.append(
            "OpenClaw applies plugin config changes to a running Gateway (hybrid reload); otherwise they apply on the "
            "next start. Verify with `hm doctor` or `openclaw plugins inspect hypermemory-cli --runtime`."
        )
        if lay.scope == "project":
            report.warnings.append(
                f"the plugin loads only for OpenClaw runs whose workspace is {lay.base} "
                "(for example `openclaw agent exec --cwd` there); its openclaw.json entry is global"
            )


# ── uninstall ────────────────────────────────────────────────────────────────


def _delete(data: dict[str, Any], path: list[str]) -> None:
    parent = _get(data, path[:-1])
    if isinstance(parent, dict):
        parent.pop(path[-1], None)


def _hand_over(change: dict[str, Any], heir: dict[str, Any], shared_items: list[dict[str, Any]]) -> None:
    """Move the shared openclaw.json records of an uninstalled install to one that remains."""
    target = heir.setdefault("openclaw_config", {"path": change["path"], "created_file": False})
    for key in ("sets", "items", "created"):
        target.setdefault(key, [])
    target["sets"] = change["sets"] + target["sets"]
    target["items"] = shared_items + target["items"]
    target["created"] = change["created"] + target["created"]
    target["created_file"] = target.get("created_file") or change.get("created_file", False)


def _apply_revert(
    data: dict[str, Any],
    path: Path,
    sets: list[dict[str, Any]],
    items: list[dict[str, Any]],
    created: list[list[str]],
    report: Report,
) -> None:
    for item in items:
        values = _get(data, item["path"])
        if isinstance(values, list) and item["item"] in values:
            values.remove(item["item"])
            report.add(f"remove  {path} {'.'.join(item['path'])}: {item['item']}")
    for record in reversed(sets):
        key = ".".join(record["path"])
        parent = _get(data, record["path"][:-1])
        if "previous" not in record:
            _delete(data, record["path"])
            report.add(f"remove  {path} {key}")
        elif isinstance(parent, dict):
            parent[record["path"][-1]] = copy.deepcopy(record["previous"])
            report.add(f"restore {path} {key}")
    # Containers setup created are removed only when they ended up empty.
    for container in sorted(created, key=len, reverse=True):
        if _get(data, container, _ABSENT) in ({}, []):
            _delete(data, container)


def _revert_config(change: dict[str, Any], others: list[dict[str, Any]], report: Report, *, dry_run: bool) -> None:
    path = Path(change["path"])
    data = _read_config(path)
    if data is None:
        return
    # Settings shared by every OpenClaw install (the plugin entry, the allowlist item) move to a
    # remaining install instead of being reverted; this install's load path is always removed.
    shared_items = [item for item in change["items"] if item["path"] != ["plugins", "load", "paths"]]
    if others and (change["sets"] or shared_items):
        _hand_over(change, others[0], shared_items)
        report.add(f"keep    {path} plugins.entries.{PLUGIN_ID} (another OpenClaw install still uses it)")
        own_items = [item for item in change["items"] if item not in shared_items]
        _apply_revert(data, path, [], own_items, change["created"], report)
    else:
        _apply_revert(data, path, change["sets"], change["items"], change["created"], report)
    if dry_run:
        return
    if change.get("created_file") and not data:
        path.unlink()
        report.add(f"delete  {path} (created by hm setup, now empty)")
    else:
        _write_config(path, data, created=False)


def uninstall(*, scope: str | None, cwd: Path, dry_run: bool = False) -> Report:
    report = Report()
    data = manifest.load()
    targets = manifest.installs_for(data, AGENT)
    if scope is not None:
        targets = {k: v for k, v in targets.items() if v["scope"] == scope}
        if scope == "project":
            root = str(git_root(cwd))
            targets = {k: v for k, v in targets.items() if v["base"] == root}
    if not targets:
        report.add(f"nothing recorded for {AGENT}{f' ({scope} scope)' if scope else ''}; nothing to remove")
        return report
    for key, entry in targets.items():
        report.add(f"uninstall {key}")
        others = [e for k, e in manifest.installs_for(data, AGENT).items() if k != key and k not in targets]
        if entry.get("openclaw_config"):
            _revert_config(entry["openclaw_config"], others, report, dry_run=dry_run)
        _uninstall_entry(entry, report, dry_run=dry_run)
        if not dry_run:
            del data["installs"][key]
    if dry_run:
        report.add("dry run: nothing was changed")
        return report
    _remove_runtime_state(data, AGENT, report)
    manifest.save(data)
    return report


# ── doctor ───────────────────────────────────────────────────────────────────

# Runs one typed hook of the installed plugin through its own register(api), the way
# OpenClaw's loader calls it, and prints the handler's result as JSON.
_HOOK_DRIVER = r"""
import { pathToFileURL } from "node:url";
const [entry, configJson, hook, eventJson, ctxJson] = process.argv.slice(1);
const handlers = {};
const logs = [];
const log = (level) => (message) => logs.push([level, String(message)]);
const mod = await import(pathToFileURL(entry).href);
mod.default.register({
  id: mod.default.id,
  pluginConfig: JSON.parse(configJson),
  logger: { info: log("info"), warn: log("warn"), debug: log("debug"), error: log("error") },
  on: (name, handler, options) => { handlers[name] = { handler, options }; },
});
const registered = Object.keys(handlers);
const result = handlers[hook] ? await handlers[hook].handler(JSON.parse(eventJson), JSON.parse(ctxJson)) : null;
process.stdout.write(JSON.stringify({ registered, result: result ?? null, logs }));
"""


def run_plugin_hook(
    plugin_dir: Path,
    plugin_config: dict[str, Any],
    hook: str,
    event: dict[str, Any],
    ctx: dict[str, Any],
    *,
    timeout: float = SELF_TEST_TIMEOUT,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Load the plugin with node, register it and run one hook; {registered, result, logs}."""
    node = shutil.which("node")
    if node is None:
        raise SetupError("node is not on PATH")
    try:
        result = subprocess.run(
            [
                node,
                "--input-type=module",
                "-e",
                _HOOK_DRIVER,
                str(plugin_dir / "index.js"),
                json.dumps(plugin_config),
                hook,
                json.dumps(event),
                json.dumps(ctx),
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise SetupError(f"the plugin's {hook} hook did not finish within {timeout:g}s") from exc
    if result.returncode != 0:
        raise SetupError(f"node exited {result.returncode}: {result.stderr.strip()[:300]}")
    try:
        return json.loads(result.stdout)
    except ValueError as exc:
        raise SetupError(f"the plugin printed no result: {result.stdout[:300]}") from exc


def _file_checks(label: str, entry: dict[str, Any]) -> list[Check]:
    checks = []
    for name, record in entry.get("files", {}).items():
        path = Path(name)
        digest = sha256_file(path)
        if digest is None:
            checks.append(Check(f"{label} {path.name}", "fail", f"{path} is missing; rerun hm setup openclaw"))
        elif digest != record["sha256"]:
            checks.append(Check(f"{label} {path.name}", "warn", f"{path} changed after hm setup wrote it"))
        else:
            checks.append(Check(f"{label} {path.name}", "pass", str(path)))
    block = entry.get("block")
    if block:
        path = Path(block["path"])
        present = path.exists() and BLOCK_BEGIN in path.read_text(encoding="utf-8")
        checks.append(
            Check(
                f"{label} instructions",
                "pass" if present else "fail",
                f"HyperMemory block {'present' if present else 'missing'} in {path}",
            )
        )
    return checks


def _config_problems(data: dict[str, Any], entry: dict[str, Any]) -> list[str]:
    plugin = _get(data, ["plugins", "entries", PLUGIN_ID]) or {}
    allow = _get(data, ["plugins", "allow"])
    checks = [
        (_get(data, ["plugins", "enabled"]) is False, "plugins.enabled is false"),
        (PLUGIN_ID in (_get(data, ["plugins", "deny"]) or []), f"plugins.deny lists {PLUGIN_ID}"),
        (
            isinstance(allow, list) and bool(allow) and PLUGIN_ID not in allow,
            f"plugins.allow does not list {PLUGIN_ID}",
        ),
        (plugin.get("enabled") is not True, f"plugins.entries.{PLUGIN_ID}.enabled is not true"),
        (
            _get(plugin, ["hooks", "allowConversationAccess"]) is not True,
            "hooks.allowConversationAccess is not true (agent_end and before_prompt_build are blocked)",
        ),
        (
            _get(plugin, ["hooks", "allowPromptInjection"]) is False,
            "hooks.allowPromptInjection is false (recall injection is blocked)",
        ),
        (
            entry["scope"] == "user"
            and entry.get("plugin_dir") not in (_get(data, ["plugins", "load", "paths"]) or []),
            f"plugins.load.paths does not list {entry.get('plugin_dir')}",
        ),
    ]
    return [message for failed, message in checks if failed]


def _config_check(label: str, entry: dict[str, Any]) -> Check:
    path = Path(entry["openclaw_config"]["path"])
    try:
        data = _read_config(path)
    except SetupError as exc:
        return Check(f"{label} openclaw.json", "fail", str(exc))
    if data is None:
        return Check(f"{label} openclaw.json", "fail", f"{path} is missing; rerun hm setup openclaw")
    problems = _config_problems(data, entry)
    if problems:
        return Check(f"{label} openclaw.json", "fail", f"{path}: {'; '.join(problems)}; rerun hm setup openclaw")
    return Check(f"{label} openclaw.json", "pass", f"{PLUGIN_ID} enabled with conversation access in {path}")


def _hm_check(label: str, plugin_config: dict[str, Any]) -> tuple[Check, str | None]:
    recorded = plugin_config.get("hmPath")
    if isinstance(recorded, str) and Path(recorded).is_file() and os.access(recorded, os.X_OK):
        return Check(f"{label} hm", "pass", f"{recorded} (recorded at setup)"), recorded
    on_path = shutil.which("hm")
    if on_path:
        return Check(
            f"{label} hm", "warn", f"recorded hm {recorded} is gone; the plugin uses {on_path} on PATH"
        ), on_path
    return Check(f"{label} hm", "fail", f"neither the recorded hm ({recorded}) nor an hm on PATH exists"), None


def _self_test(label: str, plugin_dir: Path, plugin_config: dict[str, Any]) -> Check:
    event = {"prompt": "hm doctor OpenClaw self-test", "messages": []}
    ctx = {"trigger": "user", "sessionId": "hm-doctor", "agentId": "hm-doctor"}
    try:
        outcome = run_plugin_hook(plugin_dir, plugin_config, "before_prompt_build", event, ctx)
    except SetupError as exc:
        return Check(f"{label} plugin self-test", "warn" if "node is not on PATH" in str(exc) else "fail", str(exc))
    missing = [hook for hook in HOOKS if hook not in outcome["registered"]]
    result = outcome.get("result") or {}
    recall = result.get("prependContext") or ""
    if missing:
        return Check(f"{label} plugin self-test", "fail", f"the plugin did not register {', '.join(missing)}")
    if not recall.startswith("HyperMemory recall for this message"):
        return Check(f"{label} plugin self-test", "fail", f"before_prompt_build recall did not succeed: {recall[:300]}")
    if "# HyperMemory (hm CLI)" not in (result.get("appendSystemContext") or ""):
        return Check(f"{label} plugin self-test", "fail", "before_prompt_build returned no HyperMemory protocol")
    return Check(
        f"{label} plugin self-test",
        "pass",
        f"before_prompt_build ran hm recall and injected {len(recall)} characters; agent_end registered",
    )


def _runtime_check(label: str, entry: dict[str, Any]) -> Check:
    openclaw = shutil.which("openclaw")
    if openclaw is None:
        return Check(f"{label} OpenClaw runtime", "warn", "`openclaw` is not on PATH; could not ask OpenClaw itself")
    env = dict(os.environ)
    if entry["scope"] == "project":
        # A workspace plugin is discovered only in its workspace; inspect from the project's.
        env["OPENCLAW_WORKSPACE_DIR"] = entry["base"]
    try:
        result = subprocess.run(
            [openclaw, "plugins", "inspect", PLUGIN_ID, "--runtime", "--json"],
            capture_output=True,
            text=True,
            timeout=INSPECT_TIMEOUT,
            check=False,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return Check(f"{label} OpenClaw runtime", "fail", f"openclaw plugins inspect took over {INSPECT_TIMEOUT:g}s")
    try:
        report = json.loads(result.stdout)
    except ValueError:
        detail = (result.stderr or result.stdout).strip()[:300]
        return Check(f"{label} OpenClaw runtime", "fail", f"openclaw plugins inspect failed: {detail}")
    plugin = report.get("plugin") or {}
    hooks = {hook.get("name") for hook in report.get("typedHooks") or [] if isinstance(hook, dict)}
    missing = [hook for hook in HOOKS if hook not in hooks]
    access = (report.get("policy") or {}).get("allowConversationAccess")
    if not plugin.get("enabled") or plugin.get("status") != "loaded" or missing or access is not True:
        return Check(
            f"{label} OpenClaw runtime",
            "fail",
            f"status={plugin.get('status')} enabled={plugin.get('enabled')} conversation access={access} "
            f"missing hooks={missing or 'none'}",
        )
    return Check(
        f"{label} OpenClaw runtime",
        "pass",
        f"OpenClaw loaded {PLUGIN_ID} from {plugin.get('rootDir')} with {', '.join(HOOKS)} and conversation access",
    )


def doctor_checks(entry: dict[str, Any]) -> list[Check]:
    scope = entry["scope"]
    label = f"{AGENT} ({scope}{'' if scope == 'user' else ': ' + entry['base']})"
    checks = _file_checks(label, entry)
    if not entry.get("plugin_dir"):
        checks.append(Check(f"{label} plugin", "warn", "installed with --no-hooks; recall and turn records are off"))
        return checks
    checks.append(_config_check(label, entry))
    data = _read_config(Path(entry["openclaw_config"]["path"]), strict=False) or {}
    plugin_config = _get(data, ["plugins", "entries", PLUGIN_ID, "config"]) or {}
    hm_check, hm_path = _hm_check(label, plugin_config)
    checks.append(hm_check)
    if hm_path is not None:
        checks.append(_self_test(label, Path(entry["plugin_dir"]), {**plugin_config, "hmPath": hm_path}))
    checks.append(_runtime_check(label, entry))
    return checks


__all__ = [
    "AGENT",
    "PLUGIN_ID",
    "config_path",
    "doctor_checks",
    "install",
    "layout",
    "openclaw_detected",
    "run_plugin_hook",
    "state_dir",
    "uninstall",
    "workspace_dir",
]
