"""`hm setup hermes`: HyperMemory as a Hermes Agent memory provider driven by the hm CLI.

Hermes calls a memory provider's prefetch() before every turn and sync_turn() after every
completed turn (cli/docs/agents/hermes.md has the research and source references). Setup:

- writes the provider plugin to $HERMES_HOME/plugins/hypermemory/ (plugin.yaml, the
  provider's __init__.py and cli.py from hypermemory_cli/data/hermes_plugin/, and
  settings.json with the absolute hm path and timeouts);
- writes the hypermemory-cli skill to $HERMES_HOME/skills/hypermemory-cli/SKILL.md;
- activates the provider with `hermes config set memory.provider hypermemory`,
  remembering the previous value.

Every write is recorded in the setup manifest; `hm uninstall hermes` removes exactly those
files and restores the previous memory.provider. `hm doctor` checks the files, the
activation (config.yaml and `hermes memory status`), the hm path, and runs
`hermes hypermemory selftest`, a live read-only recall from inside Hermes.
"""

from __future__ import annotations

import json
import os
import re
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
from .fileops import sha256_file
from .installer import Report, _remove_runtime_state, _skill_text, _uninstall_files, _write_owned_file
from .paths import SKILL_NAME, SetupError

AGENT = "hermes"
PROVIDER_NAME = "hypermemory"
PLUGIN_RESOURCE = "hermes_plugin"
PLUGIN_SOURCES = ("__init__.py", "cli.py")
CONFIG_KEY = "memory.provider"

# Written to settings.json; the provider reads them on every call. Recall runs before the
# model answers, so it is bounded tightly; writes run on the provider's own thread.
RECALL_TIMEOUT = 8.0
WRITE_TIMEOUT = 20.0
FLUSH_TIMEOUT = 15.0
MAX_RECALL_RESULTS = 8
# A `hermes` subcommand (config set, memory status, hypermemory selftest) starts the full CLI.
HERMES_TIMEOUT = 120.0


# ── Locations ────────────────────────────────────────────────────────────────


def hermes_home() -> Path:
    """$HERMES_HOME, else Hermes's platform default (hermes_constants.get_hermes_home)."""
    configured = os.environ.get("HERMES_HOME", "").strip()
    if configured:
        return Path(configured).expanduser()
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA", "").strip()
        return (Path(local) if local else Path.home() / "AppData" / "Local") / "hermes"
    return Path.home() / ".hermes"


def plugin_dir(home: Path) -> Path:
    return home / "plugins" / PROVIDER_NAME


def skill_file(home: Path) -> Path:
    return home / "skills" / SKILL_NAME / "SKILL.md"


def config_file(home: Path) -> Path:
    return home / "config.yaml"


def install_key(home: Path) -> str:
    return f"{AGENT}:user:{home}"


def hermes_executable() -> str:
    found = shutil.which("hermes")
    if found is None:
        raise SetupError("hermes is not on PATH; install Hermes Agent first (https://hermes-agent.nousresearch.com)")
    return found


def hm_executable() -> str:
    """The hm of the environment running this command, else the hm on PATH."""
    beside = Path(sys.executable).parent / ("hm.exe" if os.name == "nt" else "hm")
    if beside.is_file() and os.access(beside, os.X_OK):
        return str(beside)
    found = shutil.which("hm")
    if found is None:
        raise SetupError("cannot find the hm executable next to this Python or on PATH; reinstall hypermemory-cli")
    return str(Path(found).resolve())


# ── Installed text ───────────────────────────────────────────────────────────


def plugin_source(name: str) -> str:
    return resources.files("hypermemory_cli").joinpath("data", PLUGIN_RESOURCE, name).read_text(encoding="utf-8")


def plugin_yaml() -> str:
    return (
        f"name: {PROVIDER_NAME}\n"
        f"version: {__version__}\n"
        'description: "HyperMemory through the hm CLI: recall before every turn, '
        'a timeline entry and token report after every turn."\n'
        "kind: exclusive\n"
        "hooks:\n"
        "  - prefetch\n"
        "  - sync_turn\n"
        "  - on_turn_start\n"
        "  - on_memory_write\n"
        "  - on_session_end\n"
    )


def settings_text(hm_path: str) -> str:
    settings = {
        "hm_path": hm_path,
        "hm_version": __version__,
        "recall_timeout": RECALL_TIMEOUT,
        "write_timeout": WRITE_TIMEOUT,
        "flush_timeout": FLUSH_TIMEOUT,
        "max_recall_results": MAX_RECALL_RESULTS,
    }
    return json.dumps(settings, indent=2, sort_keys=True) + "\n"


def planned_files(home: Path, hm_path: str) -> dict[Path, tuple[str, int]]:
    directory = plugin_dir(home)
    files = {directory / "plugin.yaml": (plugin_yaml(), 0o644)}
    for name in PLUGIN_SOURCES:
        files[directory / name] = (plugin_source(name), 0o644)
    files[directory / "settings.json"] = (settings_text(hm_path), 0o644)
    return files


# ── memory.provider in config.yaml ───────────────────────────────────────────

_TOP_KEY = re.compile(r"^([A-Za-z_][\w-]*)\s*:(.*)$")


def _scalar(raw: str, path: Path) -> str:
    value = raw.strip()
    if value[:1] in ("'", '"'):
        quote = value[0]
        end = value.find(quote, 1)
        if end < 0:
            raise SetupError(f"{path}: unterminated quote in memory.provider")
        return value[1:end].replace("''", "'") if quote == "'" else value[1:end]
    value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
    if value[:1] in ("&", "*", "!", "{", "[", "|", ">"):
        raise SetupError(f"{path}: memory.provider uses YAML syntax hm cannot read ({value!r}); set it to a plain name")
    return "" if value in ("", "~", "null", "Null", "NULL") else value


def _memory_block(lines: list[str], path: Path) -> list[str]:
    """The lines of the top-level `memory:` block (empty when there is none)."""
    block: list[str] = []
    inside = False
    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or stripped in ("---", "..."):
            continue
        if raw[:1] not in (" ", ""):
            if inside:
                break
            match = _TOP_KEY.match(raw)
            if match and match.group(1) == "memory":
                if re.split(r"\s+#", match.group(2), maxsplit=1)[0].strip():
                    raise SetupError(f"{path}: the memory section is not in block style; hm cannot read it")
                inside = True
            continue
        if inside:
            block.append(raw)
    return block


def read_memory_provider(path: Path) -> str:
    """memory.provider from a Hermes config.yaml ("" when unset), from Hermes's block-style YAML.

    hm has no YAML library; Hermes writes config.yaml in block style, which this reads.
    Anything it cannot read with certainty is a SetupError rather than a guess.
    """
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return ""
    block = _memory_block(lines, path)
    if not block:
        return ""
    child_indent = len(block[0]) - len(block[0].lstrip(" "))
    for raw in block:
        if len(raw) - len(raw.lstrip(" ")) == child_indent:
            match = re.match(r"^provider\s*:(.*)$", raw.strip())
            if match:
                return _scalar(match.group(1), path)
    return ""


def _run_hermes(home: Path, args: list[str], *, timeout: float = HERMES_TIMEOUT) -> subprocess.CompletedProcess:
    env = {**os.environ, "HERMES_HOME": str(home)}
    try:
        return subprocess.run(
            [hermes_executable(), *args],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise SetupError(f"`hermes {' '.join(args)}` did not finish within {timeout:g}s") from exc
    except OSError as exc:
        raise SetupError(f"cannot run hermes: {exc}") from exc


def set_memory_provider(home: Path, value: str) -> None:
    """Set memory.provider the documented way and confirm config.yaml now says so."""
    result = _run_hermes(home, ["config", "set", CONFIG_KEY, value])
    current = read_memory_provider(config_file(home))
    if result.returncode != 0 or current != value:
        output = (result.stderr.strip() or result.stdout.strip())[:300]
        raise SetupError(
            f"`hermes config set {CONFIG_KEY} {value!r}` did not take effect "
            f"(exit {result.returncode}, memory.provider is {current!r}): {output}"
        )


# ── Setup ────────────────────────────────────────────────────────────────────


def _activate(entry: dict[str, Any], home: Path, report: Report, *, dry_run: bool) -> None:
    path = config_file(home)
    current = read_memory_provider(path)
    recorded = entry.get("provider")
    if current == PROVIDER_NAME:
        report.add(f"ok      {path} {CONFIG_KEY} is already {PROVIDER_NAME}")
        if recorded is None and not dry_run:
            entry["provider"] = {"config_path": str(path), "changed": False}
        return
    if current:
        report.warnings.append(
            f"{CONFIG_KEY} was {current!r}; Hermes runs one external memory provider, so hypermemory replaces it "
            "(`hm uninstall hermes` restores it)"
        )
    report.add(f"set     {path} {CONFIG_KEY}: {current or '(built-in only)'} -> {PROVIDER_NAME} (hermes config set)")
    if dry_run:
        return
    existed = path.exists()
    set_memory_provider(home, PROVIDER_NAME)
    entry["provider"] = {
        "config_path": str(path),
        "changed": True,
        "previous": current,
        "created_file": not existed,
        "sha256_after": sha256_file(path),
    }


def install(scope: str, *, cwd: Path, hooks: bool = True, dry_run: bool = False) -> Report:
    """Install the provider plugin, skill and activation; Hermes has user scope only, so `cwd` is not used."""
    if scope != "user":
        raise SetupError("Hermes has no project scope: its plugins live in $HERMES_HOME; use --scope user")
    if not hooks:
        raise SetupError("--no-hooks does not apply to hermes: the memory provider plugin is the whole integration")
    report = Report()
    home = hermes_home()
    hermes_executable()
    if not home.is_dir():
        raise SetupError(f"{home} does not exist; run `hermes` once (or set HERMES_HOME) before setup")
    cfg, problem = api.load_credentials()
    if cfg is None:
        raise SetupError(f"{problem}; the provider recalls and writes with these credentials")
    hm_path = hm_executable()
    skill_text = _skill_text(cfg, report, dry_run=dry_run)

    data = manifest.load()
    key = install_key(home)
    entry = data["installs"].get(key) or {"agent": AGENT, "scope": "user", "base": str(home), "files": {}, "dirs": []}
    for path, (text, mode) in planned_files(home, hm_path).items():
        report.add(_write_owned_file(entry, path, text, mode=mode, dry_run=dry_run))
    report.add(_write_owned_file(entry, skill_file(home), skill_text, mode=0o644, dry_run=dry_run))
    _activate(entry, home, report, dry_run=dry_run)

    if dry_run:
        report.add("dry run: nothing was written")
        return report
    entry["hm_path"] = hm_path
    entry["hm_version"] = __version__
    entry["installed_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    data["installs"][key] = entry
    manifest.save(data)
    report.add(f"record  {key} in {manifest.manifest_path()}")
    report.warnings.append("start a new Hermes session to load the provider")
    return report


# ── Uninstall ────────────────────────────────────────────────────────────────


def _restore_provider(record: dict[str, Any], home: Path, report: Report, *, dry_run: bool) -> None:
    if not record.get("changed"):
        return
    path = Path(record["config_path"])
    previous = record.get("previous") or ""
    current = read_memory_provider(path)
    if current != PROVIDER_NAME:
        report.warnings.append(f"left {CONFIG_KEY} as {current!r} in {path}: it changed after hm setup")
        return
    if record.get("created_file") and sha256_file(path) == record.get("sha256_after"):
        report.add(f"delete  {path} (created by hm setup, unchanged since)")
        if not dry_run:
            path.unlink()
        return
    report.add(f"set     {path} {CONFIG_KEY}: {PROVIDER_NAME} -> {previous or '(built-in only)'} (hermes config set)")
    if dry_run:
        return
    try:
        set_memory_provider(home, previous)
    except SetupError as exc:
        report.warnings.append(f"could not restore {CONFIG_KEY} ({exc}); set it to {previous!r} in {path}")


def _remove_bytecode(entry: dict[str, Any], report: Report) -> None:
    """Hermes compiles the plugin's modules on import; remove only their .pyc files."""
    stems = {Path(name).stem for name in entry.get("files", {}) if name.endswith(".py")}
    for directory in {Path(name).parent / "__pycache__" for name in entry.get("files", {}) if name.endswith(".py")}:
        if not directory.is_dir():
            continue
        for compiled in directory.glob("*.pyc"):
            if compiled.name.split(".", 1)[0] in stems:
                compiled.unlink()
        if not any(directory.iterdir()):
            directory.rmdir()
            report.add(f"rmdir   {directory}")


def uninstall(*, scope: str | None, cwd: Path, dry_run: bool = False) -> Report:
    """Reverse the recorded install; Hermes has user scope only, so `cwd` is not used."""
    report = Report()
    if scope == "project":
        report.add("nothing recorded for hermes (project scope); nothing to remove")
        return report
    data = manifest.load()
    targets = manifest.installs_for(data, AGENT)
    if not targets:
        report.add("nothing recorded for hermes; nothing to remove")
        return report
    for key, entry in targets.items():
        report.add(f"uninstall {key}")
        home = Path(entry["base"])
        if entry.get("provider"):
            _restore_provider(entry["provider"], home, report, dry_run=dry_run)
        _uninstall_files(entry.get("files", {}), report, dry_run=dry_run)
        if not dry_run:
            _remove_bytecode(entry, report)
            for name in sorted(entry.get("dirs", []), key=lambda d: len(Path(d).parts), reverse=True):
                path = Path(name)
                if path.is_dir() and not any(path.iterdir()):
                    path.rmdir()
                    report.add(f"rmdir   {path}")
            del data["installs"][key]
    if dry_run:
        report.add("dry run: nothing was changed")
        return report
    _remove_runtime_state(data, AGENT, report)
    manifest.save(data)
    return report


# ── Doctor ───────────────────────────────────────────────────────────────────


def _last_json(text: str) -> dict[str, Any] | None:
    for line in reversed(text.strip().splitlines()):
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


def _read_settings(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _file_checks(label: str, entry: dict[str, Any]) -> list[Check]:
    checks = []
    for name, record in entry.get("files", {}).items():
        path = Path(name)
        digest = sha256_file(path)
        title = f"{label} {path.parent.name}/{path.name}"
        if digest is None:
            checks.append(Check(title, "fail", f"{path} is missing; rerun hm setup hermes"))
        elif digest != record["sha256"]:
            checks.append(Check(title, "warn", f"{path} changed after hm setup wrote it"))
        else:
            checks.append(Check(title, "pass", str(path)))
    return checks


def _hm_path_check(label: str, home: Path) -> Check:
    recorded = _read_settings(plugin_dir(home) / "settings.json").get("hm_path")
    if isinstance(recorded, str) and os.path.isfile(recorded) and os.access(recorded, os.X_OK):
        return Check(f"{label} hm path", "pass", recorded)
    on_path = shutil.which("hm")
    if on_path:
        return Check(f"{label} hm path", "warn", f"recorded {recorded!r} is gone; the provider uses {on_path}")
    return Check(f"{label} hm path", "fail", f"recorded {recorded!r} is gone and no hm on PATH")


def _enabled_check(label: str, home: Path) -> Check:
    """memory.provider in config.yaml, confirmed by Hermes itself (`hermes memory status`)."""
    title = f"{label} provider enabled"
    try:
        configured = read_memory_provider(config_file(home))
        status = _run_hermes(home, ["memory", "status"])
    except SetupError as exc:
        return Check(title, "fail", str(exc))
    active = re.search(r"^\s*Provider:\s+(\S+)", status.stdout, re.M)
    reported = active.group(1) if active else "?"
    available = re.search(r"^\s*Status:\s+available", status.stdout, re.M) is not None
    if configured == PROVIDER_NAME and reported == PROVIDER_NAME and available:
        return Check(title, "pass", f"hermes memory status: {PROVIDER_NAME}, available")
    return Check(
        title,
        "fail",
        f"memory.provider is {configured!r} in {config_file(home)}; `hermes memory status` reports provider "
        f"{reported!r}, {'available' if available else 'not available'}; rerun hm setup hermes",
    )


def _self_test_check(label: str, home: Path) -> Check:
    """`hermes hypermemory selftest`: the provider loaded by Hermes runs one live, read-only recall."""
    title = f"{label} provider self-test"
    try:
        selftest = _run_hermes(home, [PROVIDER_NAME, "selftest", "--json"])
    except SetupError as exc:
        return Check(title, "fail", str(exc))
    result = _last_json(selftest.stdout)
    if result is None:
        output = (selftest.stderr.strip() or selftest.stdout.strip())[-300:]
        return Check(title, "fail", f"no JSON from hermes {PROVIDER_NAME} selftest: {output}")
    if not result.get("ok"):
        return Check(title, "fail", str(result.get("error") or result))
    return Check(
        title,
        "pass",
        f"Hermes ({result.get('python')}) loaded the provider; hm {result.get('hm_version')} recall returned "
        f"{result.get('recall_results')} result(s)",
    )


def doctor_checks(entry: dict[str, Any]) -> list[Check]:
    home = Path(entry["base"])
    label = f"hermes ({home})"
    checks = [*_file_checks(label, entry), _hm_path_check(label, home)]
    enabled = _enabled_check(label, home)
    checks.append(enabled)
    # The plugin's `hermes hypermemory` command exists only while the provider is active;
    # otherwise Hermes would read the words as a chat prompt, so the self-test needs a pass here.
    if enabled.status == "pass":
        checks.append(_self_test_check(label, home))
    return checks
