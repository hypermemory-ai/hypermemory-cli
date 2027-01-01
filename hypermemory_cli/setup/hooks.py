"""`hm hook <event> --agent claude|codex`: the lifecycle hook runtime.

Ported from the marketplace plugins' hooks:
- SessionStart injects the rules (Claude Code) or the full HyperMemory skill (Codex, which takes
  longer hook text). UserPromptSubmit injects the turn's instructions, runs a real recall over REST
  with the prompt and injects the top results, so recall happens every turn even if the model skips it.
- Stop enforces persistence (plugin require-writer.py): Claude must dispatch the memory-writer
  agent and write text after it; in Codex `hm timeline-write` and `hm hm_tokens` must have succeeded,
  which they note themselves in the session's state (note_timeline_written, keep_split).
  Unlike the plugin, a turn is blocked at most three times (stop_hook_active rounds are counted
  per turn in the hook state), then allowed to end with a stderr warning so it can never loop.
- SubagentStop (Claude Code) sends the memory writer back until it has saved the turn; a turn that
  still was not saved is handed to the next one.
- PreToolUse (Claude Code) refuses the tools of a HyperMemory connector on the person's Claude account,
  which would search and save the same memory a second time. In a cloud session it lets them pass.
- When a turn may end, Stop also reports the exact token usage since the last turn it counted,
  read from the agent's own log (hypermemory_cli.setup.usage).

Organization members also get their organization's memory: the prompt hook sends the project's
`hm org use` binding with the recall and injects the organization's results after the user's own,
and SessionStart asks the agent to have the user pick an organization when they belong to several
and the project has no binding yet (see hypermemory_cli.projects and hypermemory_cli.org_memory).

The injected skill is the one bundled with this package, or a newer server copy cached by
`hm setup` / `hm doctor`; the hooks never fetch it over the network.

SessionStart and UserPromptSubmit fail open: on network, auth or cache problems they still
inject what they have and write one stderr note. Stop blocks only on a verified missing write.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .. import org_memory, projects
from ..errors import HyperMemoryError
from . import api, content, manifest, messages, usage, weekly_job
from . import skill as skill_cache
from .fileops import atomic_write
from .paths import WRITER_AGENT_NAME, SetupError, codex_home, hook_state_dir
from .usage import read_jsonl

# Each step of the prompt hook's recall: the request, at most one OAuth refresh after a 401,
# and one retry. Three steps stay inside the 15 s hook timeout (content.HOOK_TIMEOUT).
RECALL_TIMEOUT = 4.0
RECALL_LIMIT = 8
RECALL_DESCRIPTION_CHARS = 280
RECALL_QUERY_CHARS = 1000
# SessionStart's overview call (for the caller's organizations) has the same per-step bound.
OVERVIEW_TIMEOUT = RECALL_TIMEOUT
STATE_TURNS_KEPT = 50
# Claude Code re-runs the Stop hook after every block (stop_hook_active=true). A turn is
# blocked at most this many times; after that it may end, with a stderr warning, so a
# model that cannot dispatch the writer is never trapped in a loop.
STOP_BLOCK_LIMIT = 3
STOP_FEEDBACK_PREFIX = "Stop hook feedback:"
STOP_REASON_MARKER = "BLOCKED by the HyperMemory Stop hook"
STATE_MAX_AGE_SECONDS = 30 * 24 * 3600
# The Stop hook has 10 s (content.HOOK_TIMEOUT). A token report takes at most three steps of
# this length (request, OAuth refresh, retry), and none is started after the budget, so the
# last one still ends inside the hook's timeout. What is left is sent after the next turn.
TOKEN_REPORT_TIMEOUT = 2.0
TOKEN_REPORT_BUDGET = 2.0
# Reports kept while the server cannot be reached; beyond that the oldest are dropped with a note.
TOKEN_REPORTS_KEPT = 200

# A writer that has not finished after this long will not: the conversation was closed on it.
WRITER_MAX_SECONDS = 15 * 60
# Claude Code writes transcripts in the background, so a command that just succeeded may not be in
# the file yet. The SubagentStop hook looks again for this long before it calls a save missing.
TRANSCRIPT_LAG_SECONDS = 2.0
TRANSCRIPT_POLL_SECONDS = 0.25
# Codex does not flush its log before the Stop hook, so the last call's usage can still be on its way.
# Short, so that the token reports after it still end inside the hook's timeout.
CODEX_LOG_LAG_SECONDS = 1.0

# The writer's instructions file. A dispatch that names it counts as the writer (see _writer_not_loaded).
WRITER_FILE_NAME = f"{WRITER_AGENT_NAME}.md"

LIGHTWEIGHT_MAX_CHARS = 80
ACKNOWLEDGEMENTS = frozenset({"hey", "hello", "hi", "howdy", "thanks", "thank you", "okay", "ok", "got it"})

EVENT_NAMES = {argument: event for event, argument in content.EVENT_ARG.items()}

# The skill writes `hm --json COMMAND`, the instructions `hm COMMAND`.
_HM_TIMELINE = re.compile(r"(?<![\w-])hm\s+(?:--json\s+)?timeline-write\b")
_HM_COMMAND = re.compile(r"(?<![\w-])hm\s+(?:--json\s+)?[a-z]")
# The call a finished background task belongs to, in the app's notification.
_NOTIFIED_CALL = re.compile(r"<tool-use-id>([^<]+)</tool-use-id>")

# An error of the writer is quoted to the next turn up to this length.
WRITER_ERROR_CHARS = 300
_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,160}$")


@dataclass
class HookResult:
    output: dict[str, Any] | None = None
    notes: list[str] = field(default_factory=list)

    def stdout(self) -> str:
        return json.dumps(self.output) if self.output is not None else ""


def is_lightweight(text: str | None) -> bool:
    if not isinstance(text, str):
        return False
    words = re.sub(r"[^a-z ]+", " ", text.lower()).split()
    return len(text.strip()) <= LIGHTWEIGHT_MAX_CHARS and bool(words) and " ".join(words) in ACKNOWLEDGEMENTS


# ── Skill text ───────────────────────────────────────────────────────────────


def _skill_section(agent: str, notes: list[str]) -> str:
    try:
        skill = skill_cache.effective()
    except OSError as exc:
        notes.append(f"HyperMemory: the bundled skill could not be read: {exc}")
        return (
            "HyperMemory skill text is unavailable on this machine (run `hm doctor`). Follow this protocol:\n\n"
            + content.instructions_block(agent)
        )
    return (
        f"=== hypermemory-cli SKILL v{skill['version']} (injected by the hm hook; this IS the skill — "
        "follow every rule in it this turn) ===\n"
        f"{skill['content'].strip()}\n=== end hypermemory-cli SKILL ==="
    )


# ── Per-session state: the turns, and the point tokens are counted from ──────


def _state_path(agent: str, session_id: str) -> Path | None:
    if not isinstance(session_id, str) or not _SAFE_ID.match(session_id):
        return None
    return hook_state_dir(agent) / f"{session_id}.json"


def _read_state(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"turns": 0, "recent": {}}
    if not isinstance(data, dict):
        return {"turns": 0, "recent": {}}
    data.setdefault("turns", 0)
    data.setdefault("recent", {})
    return data


def _prune_sessions(directory: Path) -> None:
    """Drop counters of sessions idle for 30 days; runs once per new session."""
    cutoff = time.time() - STATE_MAX_AGE_SECONDS
    for old in directory.glob("*.json") if directory.is_dir() else []:
        with contextlib.suppress(OSError):
            if old.stat().st_mtime < cutoff:
                old.unlink()


def record_turn(agent: str, payload: dict[str, Any], lightweight: bool) -> int | None:
    """Count this prompt in the session and remember whether it was lightweight; returns its number."""
    path = _state_path(agent, payload.get("session_id"))
    if path is None:
        return None
    if not path.exists():
        _prune_sessions(path.parent)
    state = _read_state(path)
    state["turns"] = int(state["turns"]) + 1
    # The Stop hook counts tokens from the first prompt it sees on, so a conversation that
    # was already running (or a resumed one) does not report its past as today's usage.
    state.setdefault("tokens_since", datetime.now(timezone.utc).isoformat())
    turn_id = payload.get("turn_id")
    if isinstance(turn_id, str) and turn_id:
        recent = state["recent"]
        if turn_id not in recent:
            # What the last turn saved says nothing about this one. A message sent while the turn is
            # still running keeps its turn id.
            state.pop("timeline_written", None)
            state.pop("split", None)
        recent[turn_id] = {"lightweight": lightweight, "sequence": state["turns"], "at": time.time()}
        for stale in sorted(recent, key=lambda k: recent[k].get("at", 0))[:-STATE_TURNS_KEPT]:
            del recent[stale]
    atomic_write(path, json.dumps(state, indent=2) + "\n")
    return state["turns"]


def turn_record(agent: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    path = _state_path(agent, payload.get("session_id"))
    turn_id = payload.get("turn_id")
    if path is None or not isinstance(turn_id, str):
        return None
    record = _read_state(path)["recent"].get(turn_id)
    return record if isinstance(record, dict) else None


# ── Recall ───────────────────────────────────────────────────────────────────


def _format_results(results: list[dict[str, Any]]) -> str:
    lines = []
    for item in results[:RECALL_LIMIT]:
        key = item.get("key") or item.get("entity_id") or "?"
        node_type = item.get("node_type") or item.get("node_type_result") or "node"
        description = " ".join(str(item.get("description") or "").split())
        if len(description) > RECALL_DESCRIPTION_CHARS:
            description = description[: RECALL_DESCRIPTION_CHARS - 1] + "…"
        lines.append(f"- {key} [{node_type}]: {description}")
    return "\n".join(lines)


def project_dir(payload: dict[str, Any]) -> Path:
    """The session's directory: the payload's cwd (Claude Code, Codex and Kimi send one), else the
    hook process's working directory, which agents that send none set to the session's directory."""
    if "cwd" not in payload:
        return Path.cwd()
    cwd = payload["cwd"]
    if not isinstance(cwd, str) or not Path(cwd).is_absolute():
        raise HyperMemoryError(f"the hook payload's cwd is not an absolute path: {cwd!r}", code="invalid_payload")
    return Path(cwd)


def _project_binding(payload: dict[str, Any]) -> tuple[Path, projects.Binding | None]:
    root = projects.project_root(project_dir(payload))
    return root, projects.binding_for(root)


def _organization_section(data: dict[str, Any], root: Path, notes: list[str]) -> str | None:
    """The organization part of the hook's recall, or None when there is nothing to say."""
    try:
        memory = org_memory.from_recall(data)
    except org_memory.OrgMemoryError as exc:
        notes.append(f"HyperMemory: the recall answer's organization memory is malformed: {exc}")
        return f"HyperMemory organization memory: unreadable ({exc}). Only the user's own memories are above."
    if memory is None or memory.status == "excluded":
        return None
    if memory.status == "included":
        where = f"{memory.name} (organization {memory.organization_id})"
        if not memory.results:
            return f"HyperMemory organization memory from {where}: no matching memories."
        return (
            f"HyperMemory organization memory from {where}, top {min(len(memory.results), RECALL_LIMIT)}. "
            "These nodes are in the organization's shared graph, not the user's: use them, but `hm nodes`, "
            "`hm update`, `hm forget` and `hm relate` act only on the user's own graph:\n"
            + _format_results(memory.results)
        )
    if memory.status == "selected_graph":
        return (
            f"HyperMemory organization memory: this credential's graph is the {memory.name} organization's "
            "graph, so the memories above are that organization's memory."
        )
    if memory.status == "selection_required":
        return (
            f"HyperMemory organization memory: not included. This project ({root}) is not bound to an "
            f"organization and the user belongs to {len(memory.organizations)}: "
            f"{org_memory.choices(memory.organizations)}. Before other work, ask the user which organization "
            "this project belongs to (or none, for personal memory only), then run `hm org use ORGANIZATION_ID` "
            "or `hm org use none` in this project."
        )
    notes.append(f"HyperMemory: organization recall failed: {memory.error}")
    source = f"from {memory.name} " if memory.name else ""
    return (
        f"HyperMemory organization memory {source}failed ({memory.error}). The memories above are the user's own only."
    )


def _recall_section(prompt: str, notes: list[str], payload: dict[str, Any]) -> str:
    cfg, problem = api.load_credentials()
    if cfg is None:
        notes.append(f"HyperMemory: recall skipped, {problem}")
        return f"HyperMemory recall: not run ({problem}). Ask the user to run `hm login`."
    try:
        root, binding = _project_binding(payload)
    except HyperMemoryError as exc:
        # Recalling without the binding could include an organization this project opted out of.
        notes.append(f"HyperMemory: recall skipped, {exc.message}")
        return f"HyperMemory recall: not run ({exc.message}). Tell the user."
    try:
        results, data = api.recall(
            cfg,
            prompt[:RECALL_QUERY_CHARS],
            timeout=RECALL_TIMEOUT,
            organization_id=binding.organization_id if binding is not None else None,
        )
    except api.ApiError as exc:
        notes.append(f"HyperMemory: recall failed: {exc}")
        text = f'HyperMemory recall: failed ({exc}). Run `hm recall "keywords"` yourself before answering.'
        if exc.kind == "http" and binding is not None and not binding.excluded:
            text += (
                f" This project is bound to the organization {binding.name} ({binding.organization_id}); if the "
                "user no longer belongs to it, ask them to choose again (`hm org list`, then `hm org use "
                "ORGANIZATION_ID` or `hm org use none`)."
            )
        return text
    if not results:
        own = "HyperMemory recall for this prompt (run by the hook): no matching memories."
    else:
        own = (
            f"HyperMemory recall for this prompt (run by the hook, top {min(len(results), RECALL_LIMIT)}; "
            "`hm nodes KEY...` gives full records):\n" + _format_results(results)
        )
    organization = _organization_section(data, root, notes)
    return own if organization is None else own + "\n\n" + organization


def _organization_question(payload: dict[str, Any], notes: list[str]) -> str | None:
    """SessionStart: when the user belongs to 2+ organizations and this project is unbound, the
    instruction to ask which one it uses. None with 0 or 1 organization, or a bound project."""
    try:
        root, binding = _project_binding(payload)
    except HyperMemoryError as exc:
        notes.append(f"HyperMemory: organization binding unreadable: {exc.message}")
        return (
            f"HyperMemory organization memory: this project's binding could not be read ({exc.message}). Tell the user."
        )
    if binding is not None:
        return None
    cfg, problem = api.load_credentials()
    if cfg is None:
        notes.append(f"HyperMemory: organization check skipped, {problem}")
        return None
    try:
        organizations = org_memory.overview_organizations(api.overview(cfg, timeout=OVERVIEW_TIMEOUT))
    except api.ApiError as exc:
        notes.append(f"HyperMemory: organization check failed: {exc}")
        return None
    except org_memory.OrgMemoryError as exc:
        notes.append(f"HyperMemory: organization check failed, the overview answer is malformed: {exc}")
        return None
    if len(organizations) < 2:
        return None
    lines = [
        f"HyperMemory organization memory: the user belongs to {len(organizations)} organizations and this "
        f"project ({root}) is not bound to one, so recall here includes none of their memory. Before any "
        "other work, ask the user which organization this project belongs to:"
    ]
    lines += [f"{n}. {org.name} (`hm org use {org.organization_id}`)" for n, org in enumerate(organizations, 1)]
    lines.append(f"{len(organizations) + 1}. None, personal memory only (`hm org use none`)")
    lines.append("Then run the chosen `hm org use` command in this project; every later recall here uses it.")
    return "\n".join(lines)


RESULTS_LEFT_OUT = "(More results were left out for length: run `hm recall` for them.)"
SKILL_LEFT_OUT = "(The rest was left out for length: read the hypermemory-cli skill file for it.)"


def _fit(head: str, tail: str, limit: int, left_out: str) -> str:
    """`head`, then as many lines of `tail` as `limit` characters allow; `left_out` marks a cut."""
    text = f"{head}\n\n{tail}"
    if len(text) <= limit:
        return text
    cut = text[: limit - len(left_out) - 1]
    return f"{cut[: cut.rindex(chr(10))]}\n{left_out}"


def _context(event: str, text: str) -> dict[str, Any]:
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


def session_start(agent: str, payload: dict[str, Any]) -> HookResult:
    result = HookResult()
    header = (
        'HyperMemory is active through the hm CLI. Run `hm overview` and `hm recall "keywords"` before '
        "your first answer in this conversation."
    )
    parts = [header]
    question = _organization_question(payload, result.notes)
    if question is not None:
        parts.append(question)
    if agent == "claude":
        try:
            if weekly_job.is_missing():
                parts.append(weekly_job.INSTRUCTION)
        except (SetupError, OSError) as exc:
            result.notes.append(f"HyperMemory: the Weekly Summary job could not be checked: {exc}")
        parts.append(content.claude_session_instructions())
    else:
        parts.append(_skill_section(agent, result.notes))
    result.output = _context("SessionStart", "\n\n".join(parts))
    return result


def _words_in_transcript(payload: dict[str, Any]) -> str:
    """The newest message of a person in the conversation so far; empty when there is none to find.

    For a prompt that does not hold it. The transcript can lag behind, be missing or be of another
    format: none of that may break the prompt.
    """
    path = payload.get("transcript_path")
    if not isinstance(path, str):
        return ""
    try:
        entries = read_jsonl(path)
    except (OSError, ValueError):
        return ""
    for entry in reversed(entries):
        if entry.get("type") != "user" or entry.get("isCompactSummary"):
            continue
        text = _claude_user_text(entry.get("message") or {}) or ""
        message = messages.read(text)
        # A meta entry is text the app added, unless it is a project's message.
        if message.kind == messages.PERSON and (not entry.get("isMeta") or messages.is_wrapped(text)):
            return message.words
    return ""


def _ends_a_job(payload: dict[str, Any]) -> bool:
    """Whether this notice says that a background job ended which is known not to be the memory writer.

    The job's call must be found in the conversation. Anything unclear counts as no job: saving the end
    of a writer would start the next writer, without end.
    """
    call = _NOTIFIED_CALL.search(str(payload.get("prompt")))
    path = payload.get("transcript_path")
    if call is None or not isinstance(path, str):
        return False
    try:
        entries = read_jsonl(path)
    except (OSError, ValueError):
        return False
    for entry in entries:
        body = (entry.get("message") or {}).get("content") if entry.get("type") == "assistant" else None
        for part in body if isinstance(body, list) else []:
            if isinstance(part, dict) and part.get("type") == "tool_use" and part.get("id") == call[1]:
                return not _is_writer_dispatch(part)
    return False


def _notice_text(agent: str, payload: dict[str, Any]) -> str:
    """What to do with a notice: save nothing, except the outcome of a job that is not the memory writer."""
    session_id = payload.get("session_id")
    if agent == "claude" and isinstance(session_id, str) and _ends_a_job(payload):
        return content.finished_job_turn(session_id)
    return content.NOTIFICATION_TURN


def user_prompt_submit(agent: str, payload: dict[str, Any]) -> HookResult:
    result = HookResult()
    message = messages.read(payload.get("prompt"))
    if message.kind == messages.NOTICE:
        # Same rule as the Stop hook: no recall and no turn count for a notification.
        result.output = _context("UserPromptSubmit", _notice_text(agent, payload))
        return result
    words = message.words
    lightweight = is_lightweight(words)
    try:
        record_turn(agent, payload, lightweight)
    except OSError as exc:
        result.notes.append(f"HyperMemory: could not record the turn: {exc}")
    parts = ["HyperMemory mandatory protocol for this turn (hm CLI)."]
    if lightweight:
        parts.append(content.LIGHTWEIGHT_TURN)
        if agent == "codex":
            parts.append(_skill_section(agent, result.notes))
        result.output = _context("UserPromptSubmit", "\n\n".join(parts))
        return result
    # The instructions come first: if anything is cut, it is a recall result, never a rule.
    session_id = payload.get("session_id") if isinstance(payload.get("session_id"), str) else "unknown"
    if agent == "claude":
        parts.append(content.claude_turn_instructions(session_id))
        unsaved = _take_unsaved(payload, result.notes)
        if unsaved:
            parts.append(content.unsaved_turns(unsaved))
        limit = content.CLAUDE_CONTEXT_LIMIT
    else:
        parts.append(content.codex_turn_instructions(session_id))
        limit = content.CODEX_CONTEXT_LIMIT
    if message.kind == messages.UNWORDED:
        # No reason to skip memory: the person's message reached the agent another way, or is on its way.
        parts.append(content.UNWORDED_TURN)
        words = _words_in_transcript(payload) if agent == "claude" else ""
    recalled = _recall_section(words, result.notes, payload) if words else ""
    text = "\n\n".join(parts)
    if recalled:
        text = _fit(text, recalled, limit, RESULTS_LEFT_OUT)
    if agent == "codex":
        # Codex takes longer hook text, so it gets the skill too. Claude Code has it installed.
        text = _fit(text, _skill_section(agent, result.notes), limit, SKILL_LEFT_OUT)
    result.output = _context("UserPromptSubmit", text)
    return result


# ── Stop enforcement ─────────────────────────────────────────────────────────


def _claude_user_text(message: dict[str, Any]) -> str | None:
    body = message.get("content")
    if isinstance(body, str):
        return body
    if isinstance(body, list):
        if any(isinstance(part, dict) and part.get("type") == "tool_result" for part in body):
            return None
        return " ".join(part.get("text", "") for part in body if isinstance(part, dict) and part.get("type") == "text")
    return None


def _claude_turn_start(entry: dict[str, Any]) -> bool:
    if entry.get("type") != "user" or entry.get("isCompactSummary"):
        return False
    # Claude Code marks a message from another session as meta, but it asks for work like any other
    # and the prompt hook treats it as a turn. Other meta entries, such as hook feedback, are not.
    if entry.get("isMeta") and (entry.get("origin") or {}).get("kind") != "peer":
        return False
    text = _claude_user_text(entry.get("message") or {})
    if not text or not text.strip():
        return False
    return messages.read(text).kind != messages.NOTICE


def _is_writer_dispatch(part: dict[str, Any]) -> bool:
    """The writer itself, or the stand-in: another agent told to follow the writer's file."""
    given = part.get("input") or {}
    return (
        part.get("type") == "tool_use"
        and part.get("name") == "Agent"
        and (given.get("subagent_type") == WRITER_AGENT_NAME or WRITER_FILE_NAME in str(given.get("prompt") or ""))
    )


def _failed_calls(entries: list[dict[str, Any]]) -> dict[str, str]:
    """The tool calls that ended in an error, with the error's text."""
    failed: dict[str, str] = {}
    for entry in entries:
        body = (entry.get("message") or {}).get("content") if entry.get("type") == "user" else None
        for part in body if isinstance(body, list) else []:
            if isinstance(part, dict) and part.get("type") == "tool_result" and part.get("is_error"):
                failed[str(part.get("tool_use_id"))] = _result_text(part)
    return failed


def _writer_not_loaded(entries: list[dict[str, Any]]) -> bool:
    """Claude Code refused the writer because this conversation does not know the agent. It reads
    the agents when a conversation starts, so one that was open before `hm setup` lacks it."""
    return any(WRITER_AGENT_NAME in error and "not found" in error for error in _failed_calls(entries).values())


def _stand_in_used(entries: list[dict[str, Any]]) -> bool:
    """The turn's last writer that started was the stand-in, whose end no hook sees."""
    failed = _failed_calls(entries)
    started = [
        part["input"].get("subagent_type")
        for entry in entries
        if entry.get("type") == "assistant"
        for part in (entry.get("message") or {}).get("content") or []
        if isinstance(part, dict) and _is_writer_dispatch(part) and part.get("id") not in failed
    ]
    return bool(started) and started[-1] != WRITER_AGENT_NAME


def _save_key(turn_key: str, entries: list[dict[str, Any]]) -> str:
    """What the save at the end of a turn is counted by: the last writer that started. A turn that the
    app wakes for a finished job can start a second one, which is a save of its own."""
    failed = _failed_calls(entries)
    started = [
        str(part.get("id"))
        for entry in entries
        if entry.get("type") == "assistant"
        for part in (entry.get("message") or {}).get("content") or []
        if isinstance(part, dict) and _is_writer_dispatch(part) and part.get("id") not in failed
    ]
    return f"{turn_key}:{started[-1]}" if started else turn_key


def _writer_file() -> str | None:
    """The writer's instructions as `hm setup` installed them, or None when they are not there."""
    for entry in manifest.installs_for(manifest.load(), "claude").values():
        for path in entry.get("files") or {}:
            if Path(path).name == WRITER_FILE_NAME and Path(path).is_file():
                return path
    return None


def _writer_dispatch_state(entries: list[dict[str, Any]]) -> tuple[bool, bool]:
    """(writer dispatched, assistant text after the last dispatch) over the turn's entries. A
    dispatch that Claude Code refused started no writer, so it does not count."""
    failed = _failed_calls(entries)
    dispatched = False
    text_after_dispatch = False
    for entry in entries:
        if entry.get("type") != "assistant":
            continue
        for part in (entry.get("message") or {}).get("content") or []:
            if not isinstance(part, dict):
                continue
            if _is_writer_dispatch(part) and part.get("id") not in failed:
                dispatched = True
                text_after_dispatch = False
            elif part.get("type") == "text" and part.get("text", "").strip() and dispatched:
                text_after_dispatch = True
    return dispatched, text_after_dispatch


def _transcript_blocks(entries: list[dict[str, Any]]) -> int:
    """How many HyperMemory Stop blocks Claude Code recorded in these transcript entries.

    Claude Code appends each block reason as a meta user entry starting "Stop hook feedback:".
    """
    count = 0
    for entry in entries:
        if entry.get("type") != "user":
            continue
        text = _claude_user_text(entry.get("message") or {})
        if text and text.lstrip().startswith(STOP_FEEDBACK_PREFIX) and STOP_REASON_MARKER in text:
            count += 1
    return count


def _prior_blocks(agent: str, payload: dict[str, Any], turn_key: str, transcript_blocks: int) -> int:
    """Blocks already issued in this turn: 0 on the turn's first Stop, else the best count available.

    Both agents send stop_hook_active=true when the stop follows a block. The count comes
    from the per-session hook state and, for Claude, the transcript's feedback entries.
    """
    if payload.get("stop_hook_active") is not True:
        return 0
    path = _state_path(agent, payload.get("session_id"))
    if path is None:
        # No per-session counter: trust the transcript, and if it shows nothing, the
        # count is unknowable, so treat the limit as reached rather than risk a loop.
        return transcript_blocks if transcript_blocks else STOP_BLOCK_LIMIT
    stored = _read_state(path).get("stop_blocks", {}).get(turn_key, 0)
    return max(transcript_blocks, stored if isinstance(stored, int) else 0, 1)


def _record_block(agent: str, payload: dict[str, Any], turn_key: str, count: int) -> None:
    path = _state_path(agent, payload.get("session_id"))
    if path is None:
        return
    state = _read_state(path)
    blocks = state.get("stop_blocks")
    blocks = blocks if isinstance(blocks, dict) else {}
    blocks.pop(turn_key, None)
    blocks[turn_key] = count
    state["stop_blocks"] = dict(list(blocks.items())[-STATE_TURNS_KEPT:])
    atomic_write(path, json.dumps(state, indent=2) + "\n")


def _capped_block(
    agent: str, payload: dict[str, Any], turn_key: str, reason: str, *, transcript_blocks: int, missing: str
) -> HookResult:
    """Block with `reason`, unless this turn was already blocked STOP_BLOCK_LIMIT times."""
    prior = _prior_blocks(agent, payload, turn_key, transcript_blocks)
    if prior >= STOP_BLOCK_LIMIT:
        return HookResult(
            notes=[
                f"HyperMemory: the Stop hook already blocked this turn {prior} times and {missing}; "
                "letting the turn end so it cannot loop. This turn was not persisted."
            ]
        )
    result = HookResult()
    if prior + 1 == STOP_BLOCK_LIMIT:
        reason += " This is the last reminder for this turn."
    try:
        _record_block(agent, payload, turn_key, prior + 1)
    except OSError as exc:
        result.notes.append(f"HyperMemory: could not record the Stop block: {exc}")
    result.output = {"decision": "block", "reason": reason}
    return result


# ── Did the memory writer save the turn? (Claude Code) ───────────────────────
#
# The Stop hook sees only that the writer was started. It runs in the background, where it can fail
# without anyone noticing: hm is logged out, a command was refused, the conversation was closed. The
# SubagentStop hook therefore keeps the writer going until `hm timeline-write`, its last step, has
# succeeded. A turn that still was not saved is handed to the next turn of the conversation.


def _checks_writer() -> bool:
    """Whether the installed hooks include SubagentStop; `hm setup` before 2.3.4 did not add it, and
    without it no writer would ever be seen to finish."""
    installs = manifest.installs_for(manifest.load(), "claude").values()
    return any("SubagentStop" in (entry.get("hooks") or {}).get("commands", {}) for entry in installs)


def _update_saves(payload: dict[str, Any], change: Callable[[dict[str, Any]], None]) -> None:
    """Apply `change` to what the session's state file says about its saves:

    - running: when each turn ended whose writer has not finished, oldest first
    - early: writers that finished before their turn ended (they ran in the foreground)
    - unsaved: why turns were not saved, until the next prompt tells the agent
    - turn: the last turn counted here; one turn can end several times, each time the app wakes it
    """
    path = _state_path("claude", payload.get("session_id"))
    if path is None:
        return
    state = _read_state(path)
    before = state.get("saves")
    saves = {"running": [], "early": 0, "unsaved": [], "turn": None, **(before or {})}
    saves = {**saves, "running": list(saves["running"]), "unsaved": list(saves["unsaved"])}
    change(saves)
    if saves != before:
        state["saves"] = saves
        atomic_write(path, json.dumps(state, indent=2) + "\n")


def _record_turn_end(payload: dict[str, Any], turn_key: str, *, writer_started: bool) -> None:
    """The turn ended, with its writer started or, after the last reminder, without one."""

    def ended(saves: dict[str, Any]) -> None:
        # hm before 2.3.16 counted by the turn alone; a conversation open during the update has such a key.
        if saves["turn"] in (turn_key, turn_key.partition(":")[0]):
            return
        saves["turn"] = turn_key
        if not writer_started:
            saves["unsaved"].append("the memory writer was not started")
        elif saves["early"]:
            saves["early"] -= 1
        else:
            saves["running"].append(time.time())

    if _checks_writer():
        _update_saves(payload, ended)


def _record_finished(payload: dict[str, Any], problem: str | None) -> None:
    """A writer finished: the one that started first, most likely. `problem` says why it saved nothing."""

    def finished(saves: dict[str, Any]) -> None:
        if saves["running"]:
            saves["running"].pop(0)
        else:
            saves["early"] += 1
        if problem is not None:
            saves["unsaved"].append(problem)

    _update_saves(payload, finished)


def _take_unsaved(payload: dict[str, Any], notes: list[str]) -> list[str]:
    """Why earlier turns of the session were not saved. They are taken off the list: the turn that
    is told about them saves them."""
    problems: list[str] = []

    def take(saves: dict[str, Any]) -> None:
        cutoff = time.time() - WRITER_MAX_SECONDS
        problems.extend(saves["unsaved"])
        problems.extend("the memory writer never finished" for at in saves["running"] if at < cutoff)
        # `early` is for the Stop hook of the same turn; an interrupted turn never ran one.
        saves.update(unsaved=[], early=0, running=[at for at in saves["running"] if at >= cutoff])

    try:
        _update_saves(payload, take)
    except OSError as exc:
        notes.append(f"HyperMemory: unsaved turns could not be read: {exc}")
    return problems


def _writer_outcome(entries: list[dict[str, Any]]) -> tuple[bool, str | None]:
    """(`hm timeline-write` succeeded, the last error of an hm command) in the writer's transcript."""
    commands: dict[str, str] = {}
    saved, error = False, None
    for entry in entries:
        body = (entry.get("message") or {}).get("content")
        for part in body if isinstance(body, list) else []:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "tool_use" and part.get("name") == "Bash":
                commands[part["id"]] = str((part.get("input") or {}).get("command") or "")
            command = commands.get(part.get("tool_use_id", "")) if part.get("type") == "tool_result" else None
            if command is None or not _HM_COMMAND.search(command):
                continue
            if part.get("is_error"):
                error = _result_text(part)
            elif _HM_TIMELINE.search(command):
                saved = True
    return saved, error


def _result_text(part: dict[str, Any]) -> str:
    """A tool result's text on one line, short enough to quote."""
    body = part.get("content")
    if not isinstance(body, str):
        body = " ".join(item.get("text", "") for item in body or [] if isinstance(item, dict))
    return " ".join(body.split())[:WRITER_ERROR_CHARS]


def subagent_stop(payload: dict[str, Any]) -> HookResult:
    """Send the memory writer back while it has not saved its turn, at most STOP_BLOCK_LIMIT times."""
    if payload.get("agent_type") != WRITER_AGENT_NAME:
        return HookResult()
    deadline = time.monotonic() + TRANSCRIPT_LAG_SECONDS
    while True:
        saved, error = _writer_outcome(read_jsonl(payload["agent_transcript_path"]))
        if saved:
            _record_finished(payload, None)
            return HookResult()
        if time.monotonic() >= deadline:
            break
        time.sleep(TRANSCRIPT_POLL_SECONDS)
    cause = f"its last error was: {error}" if error else "no `hm` command reported an error"
    reason = (
        f"{STOP_REASON_MARKER}: `hm timeline-write` has not succeeded, so this turn is not saved ({cause}). "
        "Finish the steps that are missing, then run `hm timeline-write` once. Run every `hm` command on its own."
    )
    missing = f"the memory writer could not save it, {cause}"
    result = _capped_block(
        "claude", payload, f"writer-{payload['agent_id']}", reason, transcript_blocks=0, missing=missing
    )
    if result.output is None:  # sent back often enough: the writer may finish
        _record_finished(payload, missing)
    return result


# ── Exact token usage ────────────────────────────────────────────────────────


def counts_tokens(agent: str, session_id: str) -> bool:
    """Whether the Stop hook reports the exact token usage of this session of `agent`."""
    path = _state_path(agent, session_id)
    return path is not None and "tokens_since" in _read_state(path)


def _note_for_codex_stop(session_id: str, **facts: Any) -> None:
    """Add facts about the running turn to a Codex session's state, if its prompt hook made one."""
    path = _state_path("codex", session_id)
    if path is not None and path.exists():
        atomic_write(path, json.dumps({**_read_state(path), **facts}, indent=2) + "\n")


def keep_split(session_id: str, segments: list[dict[str, Any]]) -> None:
    """Keep how the work of this Codex turn splits until the Stop hook counts its tokens."""
    _note_for_codex_stop(session_id, split=segments)


def note_timeline_written() -> None:
    """`hm timeline-write` succeeded. Inside Codex, which names the conversation to every command it
    runs, the Stop hook needs to know. The command says so itself because the log cannot: not every
    Codex history mode keeps a command's exit code, and a command's text proves nothing."""
    _note_for_codex_stop(os.environ.get("CODEX_THREAD_ID", ""), timeline_written=True)


def _only_the_writer_finished(entries: list[dict[str, Any]], since: datetime) -> bool:
    """Nothing happened after `since` but memory writers finishing: no message of the user, and no
    other background task. The app wakes the conversation for that, and the work is the writer's."""
    writers = {
        part.get("id")
        for entry in entries
        if entry.get("type") == "assistant"
        for part in (entry.get("message") or {}).get("content") or []
        if isinstance(part, dict) and _is_writer_dispatch(part)
    }
    finished: set[str | None] = set()
    for entry in entries:
        if entry.get("type") != "user" or not entry.get("timestamp") or usage.parse_time(entry["timestamp"]) <= since:
            continue
        if _claude_turn_start(entry):
            return False
        text = _claude_user_text(entry.get("message") or {}) or ""
        origin = entry.get("origin") or {}
        if messages.without_reminders(text).startswith("<task-notification>"):
            call = _NOTIFIED_CALL.search(text)
            finished.add(call[1] if call else None)
        elif origin.get("handback") is True:
            # An agent's report names the call that started it in the entry, not in its text.
            finished.add(origin.get("handbackToolUseId"))
    return bool(finished) and finished <= writers


def _dispatched_segments(entries: list[dict[str, Any]], since: datetime) -> tuple[list[dict[str, Any]], str | None]:
    """(segments, problem) of the last writer dispatch after `since`; unclassified without one."""
    prompt = None
    for entry in entries:
        if entry.get("type") != "assistant" or not entry.get("timestamp"):
            continue
        if usage.parse_time(entry["timestamp"]) <= since:
            continue
        for part in (entry.get("message") or {}).get("content") or []:
            if isinstance(part, dict) and _is_writer_dispatch(part):
                prompt = str(part["input"].get("prompt") or "")
    if prompt is None:
        return (usage.MEMORY_WORK if _only_the_writer_finished(entries, since) else usage.UNCLASSIFIED), None
    segments, problem = usage.parse_segments(prompt)
    return (segments, None) if segments is not None else (usage.UNCLASSIFIED, problem)


def _codex_log(transcript_path: str) -> list[dict[str, Any]]:
    """The rollout's entries, once the usage of the last model call is among them. A call that is not
    there in time is counted with the next turn."""
    deadline = time.monotonic() + CODEX_LOG_LAG_SECONDS
    while True:
        entries = read_jsonl(transcript_path)
        if usage.codex_turn_recorded(entries) or time.monotonic() >= deadline:
            return entries
        time.sleep(TRANSCRIPT_POLL_SECONDS)


def _count_tokens(agent: str, payload: dict[str, Any], path: Path, notes: list[str]) -> None:
    """Add the reports of the turns since the last count to the session's waiting reports."""
    entries = read_jsonl(payload["transcript_path"]) if agent == "claude" else _codex_log(payload["transcript_path"])
    state = _read_state(path)
    since = usage.parse_time(state["tokens_since"])
    session_id = payload["session_id"]
    problem = None
    if agent == "claude":
        segments, problem = _dispatched_segments(entries, since)
        span = usage.count(entries, payload["transcript_path"], session_id, since, segments)
    else:
        span = usage.count_codex(entries, codex_home(), session_id, since, state.get("split", usage.UNCLASSIFIED))
    if span is None:
        if agent == "codex":
            notes.append("HyperMemory: Codex logged no token usage for this turn; Codex before 0.155 does not")
        return
    if problem is not None:
        notes.append(f"HyperMemory: this turn's tokens are reported as unmatched work: {problem}")
    waiting = [*state.get("token_reports", []), *span.reports]
    if len(waiting) > TOKEN_REPORTS_KEPT:
        notes.append(f"HyperMemory: dropped {len(waiting) - TOKEN_REPORTS_KEPT} old token reports that were never sent")
    # The count and the point it reaches are saved together, before anything is sent: no
    # call is counted twice or left out, whatever happens to the requests.
    state["token_reports"] = waiting[-TOKEN_REPORTS_KEPT:]
    state["tokens_since"] = span.through.isoformat()
    atomic_write(path, json.dumps(state, indent=2) + "\n")


def _send_token_reports(path: Path, notes: list[str]) -> None:
    """Send the waiting reports, oldest first; those that fail stay for the next turn."""
    waiting = _read_state(path).get("token_reports", [])
    if not waiting:
        return
    cfg, problem = api.load_credentials()
    if cfg is None:
        notes.append(f"HyperMemory: {len(waiting)} token reports are waiting, {problem}")
        return
    started = time.monotonic()
    for sent, report in enumerate(waiting):
        if time.monotonic() - started > TOKEN_REPORT_BUDGET:
            notes.append(f"HyperMemory: {len(waiting) - sent} token reports wait for the next turn")
            return
        try:
            api.report_tokens(cfg, report, timeout=TOKEN_REPORT_TIMEOUT)
        except api.ApiError as exc:
            if not exc.refused:
                notes.append(f"HyperMemory: {len(waiting) - sent} token reports wait for the next turn: {exc}")
                return
            # The same report would be refused again and hold up every later one.
            notes.append(f"HyperMemory: a token report was refused and dropped: {exc}")
        # Read again, so a prompt recorded meanwhile is kept.
        state = _read_state(path)
        state["token_reports"] = [kept for kept in state.get("token_reports", []) if kept != report]
        atomic_write(path, json.dumps(state, indent=2) + "\n")


def report_tokens(agent: str, payload: dict[str, Any]) -> list[str]:
    """Report the session's exact token usage since the last count; returns notes for stderr."""
    notes: list[str] = []
    path = _state_path(agent, payload.get("session_id"))
    # Without a prompt recorded by the prompt hook there is no point to count from.
    if path is None or "tokens_since" not in _read_state(path):
        return notes
    try:
        _count_tokens(agent, payload, path, notes)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        notes.append(f"HyperMemory: tokens were not counted: {type(exc).__name__}: {exc}")
    try:
        _send_token_reports(path, notes)
    except OSError as exc:
        notes.append(f"HyperMemory: token reports were not sent: {exc}")
    return notes


def claude_stop(payload: dict[str, Any]) -> HookResult:
    """Port of the plugin's require-writer.py for the CLI writer agent, capped at STOP_BLOCK_LIMIT blocks per turn."""
    entries = read_jsonl(payload["transcript_path"])
    start = None
    for index, entry in enumerate(entries):
        if _claude_turn_start(entry):
            start = index
    if start is None or is_lightweight(messages.read(_claude_user_text(entries[start]["message"])).words):
        return HookResult()

    turn_key = str(entries[start].get("uuid") or f"line-{start}")
    turn = entries[start + 1 :]
    dispatched, text_after_dispatch = _writer_dispatch_state(turn)
    if not dispatched:
        writer_file = _writer_file() if _writer_not_loaded(turn) else None
        if writer_file is None:
            how = f"Dispatch it now (Agent tool, subagent_type '{WRITER_AGENT_NAME}')"
        else:
            how = (
                "This conversation was open before `hm setup` ran, so it does not have that agent. Dispatch a "
                f"general-purpose agent now (Agent tool) whose prompt starts with 'Read {writer_file} and follow "
                "it exactly', and do the same on later turns of this conversation. Continue it"
            )
        # A conversation that was open before `hm setup` never got the prompt hook's text, so the
        # TOKENS lines are spelled out here as well.
        reason = (
            f"{STOP_REASON_MARKER}: this turn has no {WRITER_AGENT_NAME} dispatch. {how} with the sectioned "
            f"SUMMARY ({' / '.join(content.SUMMARY_SECTIONS)}; Changed lists each status or value as old → new; "
            "hashes, IDs and paths only under Details) and the TOKENS block, then write a closing line. "
            "The writer persists it with hm store, hm update and hm timeline-write.\n"
            f"{content.claude_tokens_block(str(payload.get('session_id')))}"
        )
    elif not text_after_dispatch:
        reason = f"{STOP_REASON_MARKER}: the memory-writer dispatch was the last action. Write a closing line after it."
    else:
        # The SubagentStop hook follows only the writer itself; a stand-in would look unfinished forever.
        if not _stand_in_used(turn):
            _record_turn_end(payload, _save_key(turn_key, turn), writer_started=True)
        return HookResult()

    result = _capped_block(
        "claude",
        payload,
        turn_key,
        reason,
        transcript_blocks=_transcript_blocks(turn),
        missing="the writer step is still incomplete",
    )
    if result.output is None:  # blocked often enough: the turn ends
        _record_turn_end(payload, _save_key(turn_key, turn), writer_started=dispatched)
    return result


def codex_stop(payload: dict[str, Any]) -> HookResult:
    record = turn_record("codex", payload)
    if record is None:
        return HookResult(notes=["HyperMemory: Stop check skipped, this turn's prompt hook did not record it"])
    if record.get("lightweight"):
        return HookResult(output={})
    path = _state_path("codex", payload["session_id"])
    assert path is not None  # turn_record read the turn from it
    state = _read_state(path)
    missing = []
    if not state.get("timeline_written"):
        missing.append("`hm timeline-write`")
    if "split" not in state:
        missing.append("`hm hm_tokens`")
    if not missing:
        return HookResult(output={})
    reason = (
        f"{STOP_REASON_MARKER}: {' and '.join(missing)} {'has' if len(missing) == 1 else 'have'} not succeeded in "
        "this turn. Run only what is missing; if it failed before, its output says why. "
        'Persist the durable knowledge from this turn now: `hm recall "keywords"` before each '
        '`hm store KEY "description" --type TYPE --rels \'[...]\'`, `hm update KEY --desc "..."` for '
        'corrections, then `hm timeline-write "summary"` once and the split of this turn\'s work once: '
        f"{content.codex_split_command(payload['session_id'])}."
    )
    return _capped_block(
        "codex",
        payload,
        payload["turn_id"],
        reason,
        transcript_blocks=0,
        missing=f"{' and '.join(missing)} still did not succeed",
    )


def stop(agent: str, payload: dict[str, Any]) -> HookResult:
    try:
        result = claude_stop(payload) if agent == "claude" else codex_stop(payload)
    except (OSError, KeyError, TypeError) as exc:
        # Same as the plugin: an unreadable transcript never traps the agent.
        result = HookResult(notes=[f"HyperMemory: Stop check skipped: {type(exc).__name__}: {exc}"])
    if not result.output:
        # The turn ends. A blocked one goes on and is counted when it does end.
        result.notes.extend(report_tokens(agent, payload))
    return result


def writer_stop(payload: dict[str, Any]) -> HookResult:
    """subagent_stop, which never traps the writer when its transcript cannot be read."""
    try:
        return subagent_stop(payload)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        return HookResult(notes=[f"HyperMemory: writer check skipped: {type(exc).__name__}: {exc}"])


def pre_tool_use(payload: dict[str, Any]) -> HookResult:
    """Refuse the tools of a HyperMemory connector: on this computer the hm command does that work.

    A repository may carry these hooks into a cloud session, where the connector is the only way to
    HyperMemory, so there every tool passes.
    """
    tool = payload.get("tool_name")
    if os.environ.get("CLAUDE_CODE_REMOTE") == "true" or not isinstance(tool, str):
        return HookResult()
    if re.match(content.CONNECTOR_TOOL_PATTERN, tool) is None:
        return HookResult()
    return HookResult(
        output={
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": (
                    "HyperMemory's connector is blocked on this computer, because the hm command does its job here. "
                    'Run hm in the shell instead, for example `hm recall "keywords"`; `hm --help` lists the commands.'
                ),
            }
        }
    )


def _read_payload(text: str) -> tuple[dict[str, Any], str | None]:
    """The hook's input, and a note when it could not be read; the hook then runs with an empty one."""
    try:
        payload = json.loads(text) if text.strip() else {}
    except ValueError as exc:
        return {}, f"HyperMemory: hook payload was not JSON ({exc})"
    if not isinstance(payload, dict):
        return {}, "HyperMemory: hook payload was not a JSON object"
    return payload, None


def run(event: str, agent: str, stdin_text: str) -> HookResult:
    payload, note = _read_payload(stdin_text)
    if event == "session-start":
        result = session_start(agent, payload)
    elif event == "user-prompt-submit":
        result = user_prompt_submit(agent, payload)
    elif event == "stop":
        result = stop(agent, payload) if payload else HookResult(notes=["HyperMemory: Stop check skipped, no payload"])
    elif event == "subagent-stop":
        result = writer_stop(payload)
    elif event == "pre-tool-use":
        result = pre_tool_use(payload)
    else:
        raise ValueError(f"unknown hook event {event!r}")
    if note:
        result.notes.insert(0, note)
    if agent == "codex" and result.output is None:
        result.output = {}
    return result
