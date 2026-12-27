"""Kimi Code CLI wiring: `hm setup kimi`, `hm uninstall kimi`, its `hm doctor` checks and `hm hook ... --agent kimi`.

Kimi Code CLI (npm @moonshot-ai/kimi-code, command `kimi`) runs command hooks declared as
`[[hooks]]` tables in `$KIMI_CODE_HOME/config.toml` (default ~/.kimi-code). Research with
source references: docs/agents/kimi.md. What that means here:

- UserPromptSubmit is awaited and its stdout `{"message": ...}` is added to the prompt, so the
  hook runs a real recall and injects it with the per-turn protocol and the skill.
- Stop can block once per turn (Kimi then suppresses further Stop hooks until the turn ends).
  Its payload has no transcript, so PreToolUse (awaited, matcher Bash) records when the turn
  issues `hm timeline-write` / `hm hm_tokens`; PostToolUse is fire-and-forget and can be
  killed at turn end, so it cannot be relied on.
- Sub-agents fire Stop with the main session_id; SubagentStart / SubagentStop track them so
  a sub-agent's Stop is not blocked as if it were the main agent's.
- Kimi has no project-level config file. Project scope writes the skill and the AGENTS.md block
  into the repository and registers its hooks in the user config.toml through a project shim
  that is inert outside that repository.

The agent persists by itself with `hm` commands, as on Codex: a background writer sub-agent's
commands would arrive after the main agent's Stop.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

if os.name != "nt":
    import fcntl

from .. import __version__
from . import api, content, hooks, manifest
from .fileops import atomic_write, has_block, missing_parents, with_block
from .paths import SHIM_NAME, SKILL_NAME, Layout, SetupError, git_root

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - exercised on Python 3.10 only
    import tomli as tomllib

AGENT = "kimi"
PROJECT_ROOT_ENV = "HM_KIMI_PROJECT_ROOT"
ENV_MODEL = "__kimi_env_model__"  # Kimi's alias for a model defined by KIMI_MODEL_* variables

# event -> (hm hook argument, matcher, timeout seconds). Kimi accepts timeouts of 1-600 s.
HOOKS: dict[str, tuple[str, str | None, int]] = {
    "SessionStart": ("session-start", None, 10),
    "UserPromptSubmit": ("user-prompt-submit", None, content.HOOK_TIMEOUT["UserPromptSubmit"]),
    "PreToolUse": ("pre-tool-use", "^Bash$", 10),
    "Stop": ("stop", None, content.HOOK_TIMEOUT["Stop"]),
    "SubagentStart": ("subagent-start", None, 10),
    "SubagentStop": ("subagent-stop", None, 10),
}
EVENT_NAMES = {arg: event for event, (arg, _matcher, _timeout) in HOOKS.items()}
HOOK_COMMENT = "# HyperMemory hook, added by `hm setup kimi`; `hm uninstall kimi` removes it."

# A sub-agent that never reported SubagentStop (it failed) stops counting after Kimi's
# default sub-agent timeout of 2 hours.
SUBAGENT_MAX_AGE_SECONDS = 2 * 3600
KIMI_DOCTOR_TIMEOUT = 60.0
SELF_TEST_TIMEOUT = 30.0

# `hm timeline-write` / `hm hm_tokens`, optionally with the global --json flag before the command.
_PERSIST_COMMANDS = {
    "timeline": re.compile(r"(?<![\w.-])hm(?:\s+--json)?\s+timeline-write(?![\w-])"),
    "tokens": re.compile(r"(?<![\w.-])hm(?:\s+--json)?\s+hm_tokens(?![\w-])"),
}
_COMMAND_END = re.compile(r"&&|\|\||[;|\n]")


def kimi_home() -> Path:
    configured = os.environ.get("KIMI_CODE_HOME")
    return Path(configured).expanduser() if configured else Path.home() / ".kimi-code"


def layout(scope: str, cwd: Path | None = None) -> Layout:
    home = kimi_home()
    if scope == "user":
        shim = home / "hooks" / "hypermemory" / SHIM_NAME
        return Layout(
            agent=AGENT,
            scope=scope,
            base=home,
            shim=shim,
            hooks_file=home / "config.toml",
            skill_file=home / "skills" / SKILL_NAME / "SKILL.md",
            instructions_file=home / "AGENTS.md",
            writer_agent_file=None,
            shim_reference=f'"{shim}"',
        )
    root = git_root(cwd or Path.cwd())
    shim = root / ".kimi-code" / "hooks" / "hypermemory" / SHIM_NAME
    return Layout(
        agent=AGENT,
        scope=scope,
        base=root,
        shim=shim,
        hooks_file=home / "config.toml",  # Kimi reads no project config; see the module docstring
        skill_file=root / ".kimi-code" / "skills" / SKILL_NAME / "SKILL.md",
        # Not root/AGENTS.md: Codex's project block lives there under the same markers.
        instructions_file=root / ".kimi-code" / "AGENTS.md",
        writer_agent_file=None,
        shim_reference=f'"{shim}"',
    )


# ── Installed text ───────────────────────────────────────────────────────────


def shim_script(project_root: Path | None) -> str:
    """The shared hm hook shim with two Kimi additions in front of it.

    A project shim exports its repository root, and the hook runtime does nothing outside it.
    PreToolUse fires before every Bash call, so the payload is screened in sh first: only a
    call that mentions `timeline-write` or `hm_tokens` starts Python.
    """
    shebang, rest = content.shim_script().split("\n", 1)
    lines = [shebang, "# Kimi Code: `hm hook <event> --agent kimi` with Kimi's payload on stdin."]
    if project_root is not None:
        lines.append(f"{PROJECT_ROOT_ENV}={_sh_quote(str(project_root))}; export {PROJECT_ROOT_ENV}")
    lines += [
        'if [ "$2" = "pre-tool-use" ]; then',
        '  HM_PAYLOAD_FILE=$(mktemp "${TMPDIR:-/tmp}/hm-kimi-hook.XXXXXX") || exit 0',
        '  cat > "$HM_PAYLOAD_FILE"',
        '  if ! grep -q -e timeline-write -e hm_tokens "$HM_PAYLOAD_FILE"; then',
        '    rm -f "$HM_PAYLOAD_FILE"',
        "    exit 0",
        "  fi",
        '  exec < "$HM_PAYLOAD_FILE"',
        '  rm -f "$HM_PAYLOAD_FILE"',
        "fi",
    ]
    return "\n".join(lines) + "\n" + rest


def _sh_quote(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


def instructions_block() -> str:
    return f"""\
# HyperMemory (hm CLI) — mandatory, every turn

HyperMemory is this user's persistent memory graph. Reach it only through the `hm` command in the
shell: output is JSON on stdout, errors on stderr. Hooks installed by `hm setup kimi` run a recall
on every prompt and inject the results, this protocol and the hypermemory-cli skill
(`/skill:hypermemory-cli`).

On every substantive message:

{content._READ_STEPS}
{content.persist_steps(content.REPORT_TOKENS)}

Run these `hm` commands yourself in this main agent; do not hand memory writes to a sub-agent.
A Stop hook sends one reminder when a substantive turn ends before `hm timeline-write` and
`hm hm_tokens` have run.

{content.LIGHTWEIGHT_RULE}

If an `hm` command reports invalid credentials, tell the user to run `hm login`."""


def _model_text(model: str | None) -> tuple[str, str]:
    """(model, provider) as they appear in the hm hm_tokens field list."""
    if not model or model == ENV_MODEL:
        return "your model id", "your model's provider (moonshot for Kimi models)"
    provider = '"moonshot"' if "kimi" in model.lower() else "your model's provider (moonshot for Kimi models)"
    return f'"{model}"', provider


def tokens_fields(session_id: str, turn_sequence: int, model: str | None) -> str:
    model_text, provider_text = _model_text(model)
    return (
        f'session_id "{session_id}", turn_sequence {turn_sequence}, ai_tool "kimi_code", provider {provider_text}, '
        f'model {model_text}, measurement_quality "self_estimated", input_tokens, output_tokens, total_tokens, '
        'estimation_bias (low|neutral|high), and segments: a list of {"category", "weight"} with unique '
        "categories and integer weights totalling exactly 100"
    )


def turn_instructions(session_id: str, turn_sequence: int, model: str | None) -> str:
    return (
        "HyperMemory turn (substantive): use the recall results above before answering; run `hm recall` "
        "or `hm nodes KEY...` for anything they do not cover.\n"
        f"{content.persist_steps(content.REPORT_TOKENS)}\n"
        f"hm hm_tokens report fields: {tokens_fields(session_id, turn_sequence, model)}.\n"
        "Run them yourself, not in a sub-agent. If this turn ends before `hm timeline-write` and `hm hm_tokens` "
        "have run, the Stop hook sends one reminder; there is no second one."
    )


def stop_reason(missing: list[str], session_id: str, turn_sequence: int, model: str | None) -> str:
    return (
        f"{hooks.STOP_REASON_MARKER}: this turn has not run {' or '.join(missing)}. "
        'Persist the durable knowledge from this turn now: `hm recall "keywords"` before each '
        '`hm store KEY "description" --type TYPE --rels \'[...]\'`, `hm update KEY --desc "..."` for '
        "corrections, then `hm timeline-write \"summary\"` once and `hm hm_tokens '<json report>'` once "
        f"with these fields: {tokens_fields(session_id, turn_sequence, model)}. "
        "This is the only reminder for this turn."
    )


# ── config.toml [[hooks]] tables ─────────────────────────────────────────────


def hook_table(event: str, command: str) -> str:
    _arg, matcher, timeout = HOOKS[event]
    lines = [HOOK_COMMENT, "[[hooks]]", f"event = {json.dumps(event)}"]
    if matcher is not None:
        lines.append(f"matcher = {json.dumps(matcher)}")
    lines += [f"command = {json.dumps(command, ensure_ascii=False)}", f"timeout = {timeout}"]
    return "\n".join(lines) + "\n"


def parse_config(text: str, path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise SetupError(f"{path} is not valid TOML ({exc}); fix it before running hm setup kimi") from exc


def configured_hooks(data: dict[str, Any], path: Path) -> list[dict[str, Any]]:
    hooks_value = data.get("hooks", [])
    if not isinstance(hooks_value, list) or not all(isinstance(h, dict) for h in hooks_value):
        raise SetupError(f'{path}: "hooks" must be an array of tables ([[hooks]])')
    return hooks_value


def has_hook(data: dict[str, Any], path: Path, event: str, command: str) -> bool:
    return any(h.get("event") == event and h.get("command") == command for h in configured_hooks(data, path))


def with_hooks(text: str, tables: list[str], path: Path) -> str:
    """`text` with the [[hooks]] tables appended; refuses when the result would not parse."""
    if not tables:
        return text
    prefix = text if not text or text.endswith("\n") else text + "\n"
    updated = prefix + ("\n" if prefix.strip() else "") + "\n".join(tables)
    try:
        tomllib.loads(updated)
    except tomllib.TOMLDecodeError as exc:
        raise SetupError(
            f"cannot add [[hooks]] tables to {path} ({exc}); if it declares hooks as an inline array, "
            "rewrite them as [[hooks]] tables and rerun"
        ) from exc
    return updated


_HEADER = re.compile(r"^\s*\[")


def _hook_tables(lines: list[str]) -> Iterator[tuple[int, int, dict[str, Any]]]:
    """(first line, end line, parsed table) of each [[hooks]] table, with setup's comment above it."""
    starts = [i for i, line in enumerate(lines) if _HEADER.match(line)]
    for n, start in enumerate(starts):
        if lines[start].strip().replace(" ", "") != "[[hooks]]":
            continue
        end = starts[n + 1] if n + 1 < len(starts) else len(lines)
        # Blank and comment lines right before the next header belong to that next table.
        while end > start + 1 and (not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")):
            end -= 1
        try:
            table = tomllib.loads("".join(lines[start:end]))["hooks"][0]
        except (tomllib.TOMLDecodeError, KeyError, IndexError, TypeError):
            continue
        first = start
        if first > 0 and lines[first - 1].strip() == HOOK_COMMENT:
            first -= 1
            # The blank separator setup wrote before its comment.
            if first > 0 and not lines[first - 1].strip():
                first -= 1
        yield first, end, table


def without_hooks(text: str, commands: set[str], path: Path) -> tuple[str, int]:
    """`text` without the [[hooks]] tables whose command is in `commands`, and how many went.

    Tables are cut line by line (from their header to the next table header) together with
    the comment line setup wrote above them, so everything else keeps its exact bytes. The
    result must parse to the same document minus those hooks, or nothing is changed.
    """
    lines = text.splitlines(keepends=True)
    drop: set[int] = set()
    removed = 0
    for first, end, table in _hook_tables(lines):
        if table.get("command") in commands:
            removed += 1
            drop.update(range(first, end))
    if not removed:
        return text, 0
    updated = "".join(line for i, line in enumerate(lines) if i not in drop)
    before = parse_config(text, path)
    expected = dict(before)
    kept = [h for h in configured_hooks(before, path) if h.get("command") not in commands]
    if kept:
        expected["hooks"] = kept
    else:
        expected.pop("hooks", None)
    try:
        after = tomllib.loads(updated)
    except tomllib.TOMLDecodeError:
        after = None
    if after != expected:
        raise SetupError(
            f"could not remove the HyperMemory [[hooks]] tables from {path} without changing other settings; "
            f"delete the tables whose command runs {SHIM_NAME} by hand"
        )
    return updated, removed


# ── Install / uninstall ──────────────────────────────────────────────────────


def _install_hooks(entry: dict[str, Any], lay: Layout, *, dry_run: bool) -> list[str]:
    path = lay.hooks_file
    exists = path.exists()
    original = path.read_text(encoding="utf-8") if exists else ""
    text = original
    previous = entry.get("hooks") or {}
    commands = {event: lay.hook_command(arg) for event, (arg, _m, _t) in HOOKS.items()}
    lines = []
    stale = {c for c in (previous.get("commands") or {}).values() if c not in commands.values()}
    if stale:
        # A shim that moved (another KIMI_CODE_HOME or repository path) leaves old commands behind.
        text, count = without_hooks(text, stale, path)
        lines.append(f"remove  {path}: {count} stale HyperMemory hook(s)")
    data = parse_config(text, path)
    tables = []
    for event, command in commands.items():
        present = has_hook(data, path, event, command)
        if not present:
            tables.append(hook_table(event, command))
        lines.append(f"{'ok     ' if present else 'add    '} {path} [[hooks]] {event}: {command}")
    text = with_hooks(text, tables, path)
    if not dry_run:
        if text != original:
            if not exists:
                entry["dirs"] = sorted(set(entry["dirs"]) | {str(d) for d in missing_parents(path)})
            atomic_write(path, text)
        entry["hooks"] = {
            "path": str(path),
            "format": "kimi-toml",
            "created_file": previous.get("created_file", not exists),
            "commands": commands,
        }
    return lines


def _install_block(entry: dict[str, Any], lay: Layout, *, dry_run: bool) -> str:
    path = lay.instructions_file
    exists = path.exists()
    text = path.read_text(encoding="utf-8") if exists else ""
    updated = with_block(text, instructions_block())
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


def _other_scope_note(data: dict[str, Any], lay: Layout) -> str | None:
    for entry in manifest.installs_for(data, AGENT).values():
        if entry["scope"] != lay.scope and entry.get("hooks"):
            return (
                f"Kimi Code also has a {entry['scope']}-scope HyperMemory install ({entry['base']}); inside a "
                "repository with a project install only the project hooks act, elsewhere only the user hooks."
            )
    return None


def install(scope: str, *, cwd: Path, hooks: bool = True, dry_run: bool = False) -> Any:
    from . import installer

    install_hooks = hooks  # the parameter shadows the hooks module inside this function
    report = installer.Report()
    lay = layout(scope, cwd)
    if install_hooks and os.name == "nt":
        raise SetupError("hook installation needs a POSIX shell (/bin/sh); rerun with --no-hooks on Windows")
    cfg, problem = api.load_credentials()
    if cfg is None:
        raise SetupError(f"{problem}; the installed hooks recall from your account with these credentials")
    skill_text = installer._skill_text(cfg, report, dry_run=dry_run)

    data = manifest.load()
    entry = installer._entry_for(data, lay)
    project_root = lay.base if scope == "project" else None
    if install_hooks:
        shim = shim_script(project_root)
        report.add(installer._write_owned_file(entry, lay.shim, shim, mode=0o755, dry_run=dry_run))
        report.lines.extend(_install_hooks(entry, lay, dry_run=dry_run))
    else:
        report.add("skip    hooks (--no-hooks)")
    report.add(installer._write_owned_file(entry, lay.skill_file, skill_text, mode=0o644, dry_run=dry_run))
    report.add(_install_block(entry, lay, dry_run=dry_run))

    if dry_run:
        report.add("dry run: nothing was written")
        return report
    entry["hm_version"] = __version__
    entry["installed_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    data["installs"][lay.key] = entry
    manifest.save(data)
    report.add(f"record  {lay.key} in {manifest.manifest_path()}")
    if scope == "project" and install_hooks:
        report.warnings.append(
            f"Kimi Code reads hooks only from {lay.hooks_file}; this project's hooks are registered there and "
            f"do nothing outside {lay.base}."
        )
    note = _other_scope_note(data, lay)
    if note:
        report.warnings.append(note)
    if shutil.which("kimi") is None:
        report.warnings.append("`kimi` is not on PATH; install Kimi Code CLI (npm i -g @moonshot-ai/kimi-code).")
    report.warnings.append("Start a new Kimi session (or run /reload) so it loads the hooks, skill and AGENTS.md.")
    return report


def _uninstall_hooks(hooks_record: dict[str, Any], report: Any, *, dry_run: bool) -> None:
    path = Path(hooks_record["path"])
    if not path.exists():
        return
    text = path.read_text(encoding="utf-8")
    commands = set(hooks_record["commands"].values())
    updated, removed = without_hooks(text, commands, path)
    if not removed:
        return
    for event, command in hooks_record["commands"].items():
        report.add(f"remove  {path} [[hooks]] {event}: {command}")
    if dry_run:
        return
    if hooks_record.get("created_file") and not updated.strip():
        path.unlink()
        report.add(f"delete  {path} (created by hm setup, now empty)")
    else:
        atomic_write(path, updated)


def uninstall(*, scope: str | None, cwd: Path, dry_run: bool = False) -> Any:
    from . import installer

    return installer.uninstall_recorded(AGENT, scope=scope, cwd=cwd, dry_run=dry_run, remove_entry=uninstall_entry)


def uninstall_entry(entry: dict[str, Any], report: Any, *, dry_run: bool) -> None:
    from . import installer

    if entry.get("hooks"):
        _uninstall_hooks(entry["hooks"], report, dry_run=dry_run)
    if entry.get("block"):
        installer._uninstall_block(entry["block"], report, dry_run=dry_run)
    installer._uninstall_files(entry.get("files", {}), report, dry_run=dry_run)
    if not dry_run:
        installer._remove_empty_dirs(entry.get("dirs", []), report)


# ── Hook runtime: per-session state ──────────────────────────────────────────


@contextlib.contextmanager
def _session_state(session_id: Any) -> Iterator[dict[str, Any] | None]:
    """The session's state under an exclusive lock (hooks of one event run in parallel); saved on exit."""
    path = hooks._state_path(AGENT, session_id)
    if path is None:
        yield None
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(".lock")
    with open(lock_path, "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            if not path.exists():
                _prune(path.parent)
            try:
                state = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                state = {}
            if not isinstance(state, dict):
                state = {}
            state.setdefault("turns", 0)
            state.setdefault("subagents", [])
            before = json.dumps(state, sort_keys=True)
            yield state
            if json.dumps(state, sort_keys=True) != before:
                atomic_write(path, json.dumps(state, indent=2) + "\n")
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _prune(directory: Path) -> None:
    """Drop the state and lock files of sessions idle for 30 days; runs once per new session."""
    cutoff = time.time() - hooks.STATE_MAX_AGE_SECONDS
    for old in [*directory.glob("*.json"), *directory.glob("*.lock")]:
        with contextlib.suppress(OSError):
            if old.stat().st_mtime < cutoff:
                old.unlink()


def _open_subagents(state: dict[str, Any]) -> list[dict[str, Any]]:
    cutoff = time.time() - SUBAGENT_MAX_AGE_SECONDS
    open_runs = [s for s in state.get("subagents", []) if isinstance(s, dict) and s.get("at", 0) >= cutoff]
    state["subagents"] = open_runs
    return open_runs


def prompt_text(prompt: Any) -> str:
    """Kimi sends the prompt as content parts ([{"type": "text", "text": ...}, ...])."""
    if isinstance(prompt, str):
        return prompt
    if isinstance(prompt, list):
        return " ".join(
            part["text"]
            for part in prompt
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
        )
    return ""


def ran_persist_command(command: str, name: str) -> bool:
    """True when `command` invokes `hm <timeline-write|hm_tokens>` other than for --help."""
    for match in _PERSIST_COMMANDS[name].finditer(command):
        rest = command[match.end() :]
        end = _COMMAND_END.search(rest)
        arguments = rest[: end.start()] if end else rest
        if not re.search(r"(?<!\S)(--help|-h)(?!\S)", arguments):
            return True
    return False


# ── Hook runtime: events ─────────────────────────────────────────────────────


def _message(text: str) -> dict[str, Any]:
    return {"message": text}


def session_start(payload: dict[str, Any]) -> hooks.HookResult:
    with _session_state(payload.get("session_id")) as state:
        if state is not None and isinstance(payload.get("model"), str):
            state["model"] = payload["model"]
    return hooks.HookResult()


def user_prompt_submit(payload: dict[str, Any]) -> hooks.HookResult:
    result = hooks.HookResult()
    text = prompt_text(payload.get("prompt"))
    steer = payload.get("is_steer") is True
    lightweight = not steer and hooks.is_lightweight(text)
    session_id = payload.get("session_id") if isinstance(payload.get("session_id"), str) else "unknown"
    sequence, model = 1, None
    try:
        with _session_state(payload.get("session_id")) as state:
            if state is not None:
                model = state.get("model")
                current = state.get("current")
                if steer and isinstance(current, dict):
                    sequence = current.get("sequence", state["turns"])
                else:
                    state["turns"] = int(state["turns"]) + 1
                    sequence = state["turns"]
                    state["current"] = {
                        "sequence": sequence,
                        "lightweight": lightweight,
                        "ran": {"timeline": False, "tokens": False},
                        "blocked": False,
                        "resolved": False,
                        "at": time.time(),
                    }
    except OSError as exc:
        result.notes.append(f"HyperMemory: could not record the turn: {exc}")
    parts = ["HyperMemory mandatory protocol for this turn (hm CLI)."]
    if lightweight:
        parts.append(content.LIGHTWEIGHT_TURN)
    else:
        parts.append(hooks._recall_section(text, result.notes, payload))
        if steer:
            parts.append("This message steers the running turn; the turn's HyperMemory protocol still applies.")
        else:
            parts.append(turn_instructions(session_id, sequence, model))
    parts.append(hooks._skill_section(AGENT, result.notes))
    result.output = _message("\n\n".join(parts))
    return result


def pre_tool_use(payload: dict[str, Any]) -> hooks.HookResult:
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if payload.get("tool_name") != "Bash" or not isinstance(command, str):
        return hooks.HookResult()
    found = [name for name in _PERSIST_COMMANDS if ran_persist_command(command, name)]
    if not found:
        return hooks.HookResult()
    with _session_state(payload.get("session_id")) as state:
        current = state.get("current") if state is not None else None
        if isinstance(current, dict):
            for name in found:
                current.setdefault("ran", {})[name] = True
    return hooks.HookResult()


def subagent_start(payload: dict[str, Any]) -> hooks.HookResult:
    with _session_state(payload.get("session_id")) as state:
        if state is not None:
            _open_subagents(state).append({"name": str(payload.get("agent_name") or ""), "at": time.time()})
    return hooks.HookResult()


def subagent_stop(payload: dict[str, Any]) -> hooks.HookResult:
    with _session_state(payload.get("session_id")) as state:
        if state is not None:
            open_runs = _open_subagents(state)
            name = str(payload.get("agent_name") or "")
            for index, run in enumerate(open_runs):
                if run.get("name") == name:
                    del open_runs[index]
                    break
    return hooks.HookResult()


def stop(payload: dict[str, Any]) -> hooks.HookResult:
    with _session_state(payload.get("session_id")) as state:
        current = state.get("current") if state is not None else None
        if not isinstance(current, dict):
            return hooks.HookResult(notes=["HyperMemory: Stop check skipped, no prompt of this session was recorded"])
        if current.get("lightweight") or current.get("resolved"):
            return hooks.HookResult()
        if _open_subagents(state):
            # Kimi sends a sub-agent's Stop with the main session_id and nothing that tells them apart.
            return hooks.HookResult(notes=["HyperMemory: Stop check skipped while a sub-agent is running"])
        ran = current.get("ran") or {}
        missing = [
            f"`hm {command}`"
            for name, command in (("timeline", "timeline-write"), ("tokens", "hm_tokens"))
            if not ran.get(name)
        ]
        if not missing:
            current["resolved"] = True
            return hooks.HookResult()
        if current.get("blocked"):
            current["resolved"] = True
            return hooks.HookResult(
                notes=[
                    f"HyperMemory: {' and '.join(missing)} still did not run after the Stop reminder; "
                    "this turn was not persisted"
                ]
            )
        current["blocked"] = True
        reason = stop_reason(missing, str(payload.get("session_id")), current.get("sequence", 1), state.get("model"))
    decision = {"permissionDecision": "deny", "permissionDecisionReason": reason}
    return hooks.HookResult(output={"hookSpecificOutput": decision})


def _inside(path: Any, root: Path) -> bool:
    if not isinstance(path, str) or not path:
        return False
    try:
        Path(path).resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def _handled_elsewhere(payload: dict[str, Any]) -> bool:
    """True when another HyperMemory install owns this hook call (see the module docstring)."""
    project = os.environ.get(PROJECT_ROOT_ENV)
    if project:
        return not _inside(payload.get("cwd"), Path(project))
    try:
        installs = manifest.installs_for(manifest.load(), AGENT).values()
    except (OSError, SetupError):
        return False
    return any(
        entry["scope"] == "project" and entry.get("hooks") and _inside(payload.get("cwd"), Path(entry["base"]))
        for entry in installs
    )


_HANDLERS = {
    "session-start": session_start,
    "user-prompt-submit": user_prompt_submit,
    "pre-tool-use": pre_tool_use,
    "stop": stop,
    "subagent-start": subagent_start,
    "subagent-stop": subagent_stop,
}


def run(event: str, agent: str, stdin_text: str) -> hooks.HookResult:
    """`hm hook <event> --agent kimi`: stdout JSON is Kimi's hook output; notes go to stderr."""
    if event not in _HANDLERS:
        raise ValueError(f"unknown hook event {event!r}")
    try:
        payload = json.loads(stdin_text) if stdin_text.strip() else {}
    except ValueError as exc:
        return hooks.HookResult(notes=[f"HyperMemory: hook payload was not JSON ({exc})"])
    if not isinstance(payload, dict):
        return hooks.HookResult(notes=["HyperMemory: hook payload was not a JSON object"])
    if _handled_elsewhere(payload):
        return hooks.HookResult()
    return _HANDLERS[event](payload)


# ── Doctor ───────────────────────────────────────────────────────────────────


def _self_test(lay: Layout) -> str:
    # No session_id: the hook records nothing; "ok" is a lightweight prompt: no network call.
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "cwd": str(lay.base if lay.scope == "project" else Path.home()),
        "prompt": [{"type": "text", "text": "ok"}],
        "is_steer": False,
    }
    try:
        result = subprocess.run(
            ["/bin/sh", str(lay.shim), "hook", "user-prompt-submit", "--agent", AGENT],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=SELF_TEST_TIMEOUT,
            check=False,
            cwd=payload["cwd"],
        )
    except subprocess.TimeoutExpired as exc:
        raise SetupError(f"hook did not answer within {SELF_TEST_TIMEOUT:g}s") from exc
    if result.returncode != 0:
        raise SetupError(f"hook exited {result.returncode}: {result.stderr.strip()[:300]}")
    try:
        message = json.loads(result.stdout)["message"]
    except (ValueError, KeyError, TypeError) as exc:
        raise SetupError(f"hook printed no message: {result.stderr.strip()[:300] or result.stdout[:300]}") from exc
    if "hypermemory-cli SKILL" not in message:
        raise SetupError(f"hook ran without the skill: {result.stderr.strip()[:300]}")
    return f"UserPromptSubmit self-test returned {len(message)} characters of context"


def _kimi_validation(path: Path) -> Any:
    from .doctor import Check

    kimi = shutil.which("kimi")
    if kimi is None:
        return Check("kimi config validation", "skip", "`kimi` is not on PATH; cannot run `kimi doctor config`")
    try:
        result = subprocess.run(
            [kimi, "doctor", "config", str(path)],
            capture_output=True,
            text=True,
            timeout=KIMI_DOCTOR_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Check("kimi config validation", "warn", f"`kimi doctor config` did not finish: {exc}")
    if result.returncode != 0:
        detail = " ".join((result.stdout + result.stderr).split())[:400]
        return Check("kimi config validation", "fail", f"`kimi doctor config {path}` failed: {detail}")
    return Check("kimi config validation", "pass", f"`kimi doctor config {path}` reports the file valid")


def _mcp_conflicts(lay: Layout) -> list[str]:
    """HyperMemory MCP servers configured for Kimi; CLI mode and MCP must never both be active."""
    candidates = [kimi_home() / "mcp.json"]
    if lay.scope == "project":
        candidates.append(lay.base / ".kimi-code" / "mcp.json")
    hits = []
    for path in candidates:
        try:
            servers = json.loads(path.read_text(encoding="utf-8")).get("mcpServers", {})
        except (OSError, ValueError, AttributeError):
            continue
        for name, server in servers.items() if isinstance(servers, dict) else []:
            if "hypermemory" in f"{name} {json.dumps(server)}".lower():
                hits.append(f"{path}: {name}")
    return hits


def doctor_checks(entry: dict[str, Any]) -> list[Any]:
    from . import doctor

    scope = entry["scope"]
    label = f"kimi ({scope}{'' if scope == 'user' else ': ' + entry['base']})"
    try:
        lay = layout(scope, Path(entry["base"]))
    except SetupError as exc:
        return [doctor.Check(label, "fail", str(exc))]
    checks: list[Any] = []
    record = entry.get("hooks")
    if record:
        path = Path(record["path"])
        try:
            data = parse_config(path.read_text(encoding="utf-8"), path)
            missing = [e for e, c in record["commands"].items() if not has_hook(data, path, e, c)]
        except (OSError, SetupError) as exc:
            missing, data = list(record["commands"]), None
            checks.append(doctor.Check(f"{label} config", "fail", f"{path}: {exc}"))
        if data is not None:
            if missing:
                detail = f"missing from {path}: {', '.join(missing)}; rerun hm setup kimi"
                checks.append(doctor.Check(f"{label} hooks", "fail", detail))
            else:
                checks.append(
                    doctor.Check(f"{label} hooks", "pass", f"{', '.join(record['commands'])} registered in {path}")
                )
            check = _kimi_validation(path)
            check.name = f"{label} {check.name}"
            checks.append(check)
        try:
            target = doctor._shim_target(lay.shim)
            checks.append(doctor.Check(f"{label} hook shim", "pass", f"{lay.shim} -> {target}"))
            checks.append(doctor.Check(f"{label} hook self-test", "pass", _self_test(lay)))
        except (OSError, SetupError) as exc:
            checks.append(doctor.Check(f"{label} hook shim", "fail", f"{lay.shim}: {exc}"))
    else:
        checks.append(
            doctor.Check(f"{label} hooks", "warn", "installed with --no-hooks; recall and write enforcement are off")
        )
    checks.extend(doctor._file_checks(label, entry, lay))
    conflicts = _mcp_conflicts(lay)
    if conflicts:
        checks.append(
            doctor.Check(
                f"{label} mcp",
                "warn",
                "a HyperMemory MCP server is also configured for Kimi Code ("
                + "; ".join(conflicts)
                + "); use the CLI or MCP, not both",
            )
        )
    return checks
