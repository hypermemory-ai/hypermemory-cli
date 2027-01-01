"""HyperMemory memory provider for Hermes Agent, driven by the hm CLI.

Installed into $HERMES_HOME/plugins/hypermemory/ by `hm setup hermes` and removed by
`hm uninstall hermes`. Hermes imports this module in its own interpreter, which does not
have hypermemory-cli installed, so the provider talks to HyperMemory only by running the
`hm` executable (path recorded in settings.json at setup, else `hm` on PATH) with
`--json`. Credentials are the ones `hm login` saved.

Every turn, without the model having to do anything:
- prefetch() runs `hm recall` on the user's message; Hermes appends the results to that
  message before the model answers.
- sync_turn() queues `hm timeline-write` (what was asked and answered) and `hm hm_tokens`
  (the turn's token usage: exact from Hermes's session counters in state.db, estimated
  from the text when those cannot be read) on this provider's writer thread.
- on_memory_write() mirrors Hermes's built-in memory tool writes as nodes (`hm store` /
  `hm forget`); on_session_end() records the session end and flushes queued writes.

Every call has a timeout and fails open: a missing hm, a network error or an expired
login is logged and reported to the model, never raised into Hermes.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agent.memory_provider import MemoryProvider

logger = logging.getLogger(__name__)

PROVIDER_NAME = "hypermemory"
PLUGIN_DIR = Path(__file__).resolve().parent
SETTINGS_FILE = PLUGIN_DIR / "settings.json"
# settings.json is written by `hm setup hermes`; the provider is unavailable without it.
SETTINGS_KEYS = ("hm_path", "recall_timeout", "write_timeout", "flush_timeout", "max_recall_results")

# hm exit codes (hypermemory_cli.errors.ExitCode).
EXIT_AUTH = 3
EXIT_FORBIDDEN = 4
EXIT_NOT_FOUND = 5
EXIT_NETWORK = 9

# Same rule as the Claude Code / Codex hooks: a short greeting or acknowledgement needs
# no recall and no memory write.
LIGHTWEIGHT_MAX_CHARS = 80
ACKNOWLEDGEMENTS = frozenset({"hey", "hello", "hi", "howdy", "thanks", "thank you", "okay", "ok", "got it"})

RECALL_QUERY_CHARS = 1000
RECALL_DESCRIPTION_CHARS = 280
TIMELINE_USER_CHARS = 600
TIMELINE_ASSISTANT_CHARS = 900
CHARS_PER_TOKEN = 4

_SECRET = re.compile(r"((?:api[_ -]?key|secret|password|passwd|token|private[_ -]?key)\s*[:=]\s*)\S+", re.IGNORECASE)
_HM_KEY = re.compile(r"\bhm_[A-Za-z0-9_-]{16,}")

# Hermes core tool names -> hm_tokens segment category. Anything else counts as automation.
_TOOL_CATEGORIES = {
    "memory": "memory",
    "session_search": "memory",
    "web_search": "research",
    "web_extract": "research",
    "terminal": "coding",
    "process": "coding",
    "read_file": "coding",
    "write_file": "coding",
    "patch": "coding",
    "search_files": "coding",
    "execute_code": "coding",
    "todo": "planning",
    "clarify": "chatting",
    "image_generate": "design",
    "vision_analyze": "doc_processing",
}

SYSTEM_PROMPT = """\
# HyperMemory (hm CLI)

HyperMemory is this user's persistent memory graph, reached through the `hm` command.
The hypermemory memory provider runs on every turn by itself:

- Before you answer, it runs `hm recall` on the user's message and adds the results to
  that message in a memory-context block. Use them. If they do not cover the question,
  call hypermemory_recall; hypermemory_nodes returns full records for keys you know and
  hypermemory_find traverses from a node.
- After every turn it writes a timeline entry and a token usage report itself
  (`hm timeline-write`, `hm hm_tokens`). Do not run those two commands yourself.
- Durable knowledge is yours to save: when the user states a decision, preference, fact,
  person or project worth keeping, call hypermemory_recall first to avoid duplicates,
  then hypermemory_store (with at least one relationship) or hypermemory_update, and
  connect existing nodes with hypermemory_relate. Writes made with the built-in memory
  tool are mirrored to HyperMemory automatically.
- The hypermemory-cli skill documents every `hm` command for anything the tools do not cover.

If a HyperMemory tool reports that hm is not logged in, tell the user to run `hm login`."""


# ── Settings and the hm executable ───────────────────────────────────────────


def load_settings(path: Path = SETTINGS_FILE) -> dict[str, Any] | None:
    """The settings `hm setup hermes` wrote, or None when absent, unreadable or incomplete."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or any(key not in data for key in SETTINGS_KEYS):
        return None
    return data


def resolve_hm(settings: dict[str, Any]) -> str | None:
    """The hm recorded at setup when it is still executable, else the hm on PATH."""
    recorded = settings.get("hm_path")
    if isinstance(recorded, str) and recorded and os.path.isfile(recorded) and os.access(recorded, os.X_OK):
        return recorded
    return shutil.which("hm")


class HmFailure(Exception):
    """An hm call that did not succeed; `kind` is unavailable, auth, not_found, network, timeout or error."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


def run_hm(settings: dict[str, Any], args: list[str], *, timeout: float) -> Any:
    """Run `hm --json ARGS` and return its parsed JSON stdout; raises HmFailure."""
    hm = resolve_hm(settings)
    if hm is None:
        raise HmFailure(
            "unavailable",
            f"hm not found (recorded path {settings.get('hm_path')!r} is gone and no hm on PATH); "
            "reinstall hypermemory-cli and rerun `hm setup hermes`",
        )
    try:
        proc = subprocess.run(
            [hm, "--json", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise HmFailure("timeout", f"hm {args[0]} did not finish within {timeout:g}s") from exc
    except OSError as exc:
        raise HmFailure("unavailable", f"cannot run {hm}: {exc}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.strip()
        try:
            error = json.loads(detail.splitlines()[-1]) if detail else {}
            if isinstance(error, dict) and error.get("detail"):
                detail = str(error["detail"])
        except ValueError:
            pass
        kind = {
            EXIT_AUTH: "auth",
            EXIT_FORBIDDEN: "auth",
            EXIT_NOT_FOUND: "not_found",
            EXIT_NETWORK: "network",
        }.get(proc.returncode, "error")
        if kind == "auth":
            detail = f"hm is not logged in or the login was rejected ({detail[:200]}); run `hm login`"
        raise HmFailure(kind, f"hm {args[0]} exited {proc.returncode}: {detail[:300]}")
    try:
        return json.loads(proc.stdout) if proc.stdout.strip() else {}
    except ValueError as exc:
        raise HmFailure("error", f"hm {args[0]} printed non-JSON output: {proc.stdout[:200]}") from exc


# ── Text helpers ─────────────────────────────────────────────────────────────


def is_lightweight(text: Any) -> bool:
    if not isinstance(text, str):
        return False
    words = re.sub(r"[^a-z ]+", " ", text.lower()).split()
    return len(text.strip()) <= LIGHTWEIGHT_MAX_CHARS and bool(words) and " ".join(words) in ACKNOWLEDGEMENTS


def redact(text: str) -> str:
    return _HM_KEY.sub("hm_[redacted]", _SECRET.sub(r"\1[redacted]", text))


def clip(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def message_text(content: Any) -> str:
    """The text of an OpenAI-style message content (a string or a list of parts)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(part.get("text", "")) for part in content if isinstance(part, dict) and part.get("type") == "text"
        )
    return ""


def format_recall(results: list[dict[str, Any]], limit: int) -> str:
    lines = []
    for item in results[:limit]:
        key = item.get("key") or item.get("entity_id") or "?"
        node_type = item.get("node_type") or item.get("node_type_result") or "node"
        lines.append(f"- {key} [{node_type}]: {clip(item.get('description') or '', RECALL_DESCRIPTION_CHARS)}")
    return "\n".join(lines)


# ── Turn accounting ──────────────────────────────────────────────────────────


def split_turn(messages: list[dict[str, Any]] | None, user: str, assistant: str) -> tuple[list[Any], list[Any]]:
    """(context before the turn's reply, the turn's own assistant/tool messages)."""
    if not messages:
        return [{"role": "user", "content": user}], [{"role": "assistant", "content": assistant}]
    last_user = max((i for i, m in enumerate(messages) if isinstance(m, dict) and m.get("role") == "user"), default=-1)
    return list(messages[: last_user + 1]), list(messages[last_user + 1 :])


def tool_names(turn: list[Any]) -> list[str]:
    names = []
    for message in turn:
        calls = message.get("tool_calls") if isinstance(message, dict) else None
        for call in calls if isinstance(calls, list) else []:
            function = call.get("function") if isinstance(call, dict) else None
            name = function.get("name") if isinstance(function, dict) else None
            if isinstance(name, str) and name:
                names.append(name)
    return names


def _chars(messages: list[Any]) -> int:
    total = 0
    for message in messages:
        if not isinstance(message, dict):
            continue
        total += len(message_text(message.get("content")))
        calls = message.get("tool_calls")
        for call in calls if isinstance(calls, list) else []:
            function = call.get("function") if isinstance(call, dict) else None
            if isinstance(function, dict):
                total += len(str(function.get("arguments") or "")) + len(str(function.get("name") or ""))
    return total


def segments_for(tools: list[str]) -> list[dict[str, Any]]:
    """hm_tokens segments: tool calls by category, integer weights summing to exactly 100."""
    if not tools:
        return [{"category": "chatting", "weight": 100}]
    counts: dict[str, int] = {}
    for name in tools:
        category = "memory" if name.startswith("hypermemory_") else _TOOL_CATEGORIES.get(name, "automation")
        counts[category] = counts.get(category, 0) + 1
    total = sum(counts.values())
    shares = {category: count * 100 / total for category, count in counts.items()}
    weights = {category: max(1, math.floor(share)) for category, share in shares.items()}
    by_remainder = sorted(shares, key=lambda c: (shares[c] - math.floor(shares[c]), counts[c]), reverse=True)
    index = 0
    while sum(weights.values()) < 100:
        weights[by_remainder[index % len(by_remainder)]] += 1
        index += 1
    while sum(weights.values()) > 100:
        largest = max(weights, key=lambda c: weights[c])
        weights[largest] -= 1
    return [{"category": category, "weight": weight} for category, weight in weights.items()]


def hermes_model() -> tuple[str, str]:
    """(model, provider) from the active Hermes config; "unknown" when it cannot be read."""
    try:
        from hermes_cli.config import load_config

        model_cfg = load_config().get("model")
    except Exception as exc:  # Hermes internals changed or config unreadable: report unknown
        logger.debug("HyperMemory could not read the Hermes model config: %s", exc)
        return "unknown", "unknown"
    if isinstance(model_cfg, dict):
        return str(model_cfg.get("default") or "unknown"), str(model_cfg.get("provider") or "unknown")
    if isinstance(model_cfg, str) and model_cfg:
        return model_cfg, "unknown"
    return "unknown", "unknown"


USAGE_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens")


def session_usage(hermes_home: str, session_id: str) -> dict[str, Any] | None:
    """Hermes's running token counters for a session (state.db), or None when unavailable.

    Hermes adds every API call's provider-reported usage to the session row as the
    call returns, so the difference across a turn is that turn's exact usage.
    """
    if not hermes_home or not session_id:
        return None
    path = Path(hermes_home) / "state.db"
    if not path.is_file():
        return None
    try:
        from hermes_state import SessionDB

        db = SessionDB(db_path=path, read_only=True)
        try:
            row = db.get_session(session_id)
        finally:
            db.close()
    except Exception as exc:  # Hermes internals changed or the database is busy: estimate instead
        logger.debug("HyperMemory could not read Hermes session usage: %s", exc)
        return None
    if not row:
        return None
    usage = {field: int(row.get(field) or 0) for field in USAGE_FIELDS}
    usage["model"] = row.get("model") or ""
    usage["billing_provider"] = row.get("billing_provider") or ""
    return usage


def token_report(record: dict[str, Any], before: dict[str, Any] | None, after: dict[str, Any] | None) -> dict[str, Any]:
    """The hm_tokens report for one turn: exact from Hermes's counters, else estimated from text."""
    model, provider = hermes_model()
    report: dict[str, Any] = {
        "ai_tool": "hermes",
        "session_id": record["session_id"],
        "turn_sequence": record["turn_sequence"],
        "segments": segments_for(record["tools"]),
    }
    delta = {field: after[field] - before[field] for field in USAGE_FIELDS} if before and after else None
    if delta and all(value >= 0 for value in delta.values()) and delta["input_tokens"] + delta["output_tokens"] > 0:
        # Text written to the cache is new to the model, so it is input; cache is what was read again.
        new_input = delta["input_tokens"] + delta["cache_write_tokens"]
        cache = delta["cache_read_tokens"]
        report.update(
            {
                "provider": after["billing_provider"] or provider,
                "model": after["model"] or model,
                "measurement_quality": "client_exact",
                "input_tokens": new_input,
                "output_tokens": delta["output_tokens"],
                "cache_tokens": cache,
                "cache_accounting": "separate",
                "reasoning_tokens": delta["reasoning_tokens"],
                "total_tokens": new_input + cache + delta["output_tokens"],
            }
        )
        return report
    input_tokens = math.ceil(record["input_chars"] / CHARS_PER_TOKEN)
    output_tokens = math.ceil(record["output_chars"] / CHARS_PER_TOKEN)
    report.update(
        {
            "provider": provider,
            "model": model,
            "measurement_quality": "self_estimated",
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
            # Text length misses the system prompt and repeated tool-loop context.
            "estimation_bias": "low",
        }
    )
    return report


# ── Writer thread ────────────────────────────────────────────────────────────


class Writer:
    """Runs queued writes in order on one daemon thread, so Hermes never waits on hm.

    The thread runs in a copy of the submitting context, which carries Hermes's
    per-profile HERMES_HOME override.
    """

    def __init__(self) -> None:
        self._jobs: deque[Callable[[], None]] = deque()
        self._pending = 0
        self._cond = threading.Condition()
        self._thread: threading.Thread | None = None

    def submit(self, job: Callable[[], None]) -> None:
        with self._cond:
            self._jobs.append(job)
            self._pending += 1
            if self._thread is None:
                context = contextvars.copy_context()
                self._thread = threading.Thread(
                    target=context.run, args=(self._loop,), name="hypermemory-writer", daemon=True
                )
                self._thread.start()
            self._cond.notify_all()

    def _loop(self) -> None:
        while True:
            with self._cond:
                while not self._jobs:
                    self._cond.wait()
                job = self._jobs.popleft()
            try:
                job()
            except Exception as exc:  # a write must never kill the writer
                logger.warning("HyperMemory write failed: %s", exc)
            finally:
                with self._cond:
                    self._pending -= 1
                    self._cond.notify_all()

    def flush(self, timeout: float) -> bool:
        """Wait until every queued write ran; False when `timeout` passed first."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._pending:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(remaining)
        return True


# ── Tools ────────────────────────────────────────────────────────────────────

_OBJECT = {"type": "object", "additionalProperties": True}

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "hypermemory_recall",
        "description": "Search the user's HyperMemory graph (runs hm recall). Use before storing to avoid duplicates.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Natural language query or keywords."},
                "max_results": {"type": "integer", "description": "Maximum results (server default 10)."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "hypermemory_store",
        "description": (
            "Store a new HyperMemory node (runs hm store). Key format {type}_{name}, e.g. decision_jwt_auth. "
            "Include at least one relationship to an existing node."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "key": {"type": "string"},
                "description": {"type": "string", "description": "Plain-language description, 50-300 characters."},
                "type": {
                    "type": "string",
                    "description": (
                        "user, person, organization, component, event, decision, concept, artifact, "
                        "project, technology, preference, fact, skill, rule, procedure, process, goal"
                    ),
                },
                "data": {**_OBJECT, "description": "Structured metadata."},
                "relationships": {
                    "type": "array",
                    "items": _OBJECT,
                    "description": 'Relationships, e.g. [{"to_key": "project_x", "relationship": "why they connect"}].',
                },
            },
            "required": ["key", "description"],
        },
    },
    {
        "name": "hypermemory_update",
        "description": "Update an existing HyperMemory node (runs hm update); data replaces the node's metadata.",
        "parameters": {
            "type": "object",
            "properties": {
                "key": {"type": "string"},
                "description": {"type": "string"},
                "type": {"type": "string"},
                "data": _OBJECT,
            },
            "required": ["key"],
        },
    },
    {
        "name": "hypermemory_relate",
        "description": "Connect two existing HyperMemory nodes (runs hm relate). Say why they connect.",
        "parameters": {
            "type": "object",
            "properties": {
                "from_key": {"type": "string"},
                "to_key": {"type": "string"},
                "relationship": {"type": "string", "description": "Why the two nodes connect, in plain language."},
            },
            "required": ["from_key", "to_key", "relationship"],
        },
    },
    {
        "name": "hypermemory_find",
        "description": "Traverse the HyperMemory graph from a node (runs hm find).",
        "parameters": {
            "type": "object",
            "properties": {
                "key": {"type": "string"},
                "depth": {"type": "integer"},
                "query": {"type": "string", "description": "Query that guides the traversal."},
                "max_nodes": {"type": "integer"},
            },
            "required": ["key"],
        },
    },
    {
        "name": "hypermemory_nodes",
        "description": "Full records of HyperMemory nodes by exact key (runs hm nodes).",
        "parameters": {
            "type": "object",
            "properties": {"keys": {"type": "array", "items": {"type": "string"}}},
            "required": ["keys"],
        },
    },
    {
        "name": "hypermemory_timeline_write",
        "description": "Write an extra entry to the HyperMemory activity timeline (runs hm timeline-write).",
        "parameters": {
            "type": "object",
            "properties": {"summary": {"type": "string"}, "meta": _OBJECT},
            "required": ["summary"],
        },
    },
]


class ToolArgumentError(ValueError):
    pass


def _text(args: dict[str, Any], name: str, *, required: bool = False) -> str | None:
    value = args.get(name)
    if value is None or value == "":
        if required:
            raise ToolArgumentError(f"{name} is required")
        return None
    if not isinstance(value, str):
        raise ToolArgumentError(f"{name} must be a string")
    return value


def _integer(args: dict[str, Any], name: str) -> str | None:
    value = args.get(name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ToolArgumentError(f"{name} must be a positive integer")
    return str(value)


def _json_option(args: dict[str, Any], name: str, kind: type) -> str | None:
    value = args.get(name)
    if value is None:
        return None
    if not isinstance(value, kind):
        raise ToolArgumentError(f"{name} must be a JSON {'object' if kind is dict else 'array'}")
    return json.dumps(value)


def _options(pairs: list[tuple[str, str | None]]) -> list[str]:
    """`--flag=value` for each given value, so a value starting with "-" is never read as an option."""
    return [f"{flag}={value}" for flag, value in pairs if value is not None]


def tool_argv(tool: str, args: dict[str, Any]) -> list[str]:
    """The hm arguments for one tool call; positionals follow `--` so they are never read as options."""
    if tool == "hypermemory_recall":
        options = _options([("--max-results", _integer(args, "max_results"))])
        return ["recall", *options, "--", _text(args, "query", required=True)]
    if tool == "hypermemory_store":
        options = _options(
            [
                ("--type", _text(args, "type")),
                ("--data", _json_option(args, "data", dict)),
                ("--rels", _json_option(args, "relationships", list)),
            ]
        )
        return ["store", *options, "--", _text(args, "key", required=True), _text(args, "description", required=True)]
    if tool == "hypermemory_update":
        options = _options(
            [
                ("--desc", _text(args, "description")),
                ("--type", _text(args, "type")),
                ("--data", _json_option(args, "data", dict)),
            ]
        )
        if not options:
            raise ToolArgumentError("give at least one of description, type or data")
        return ["update", *options, "--", _text(args, "key", required=True)]
    if tool == "hypermemory_relate":
        return [
            "relate",
            *_options(
                [
                    ("--from", _text(args, "from_key", required=True)),
                    ("--to", _text(args, "to_key", required=True)),
                    ("--rel", _text(args, "relationship", required=True)),
                ]
            ),
        ]
    if tool == "hypermemory_find":
        options = _options(
            [
                ("--depth", _integer(args, "depth")),
                ("--query", _text(args, "query")),
                ("--max", _integer(args, "max_nodes")),
            ]
        )
        return ["find", *options, "--", _text(args, "key", required=True)]
    if tool == "hypermemory_nodes":
        keys = args.get("keys")
        if not isinstance(keys, list) or not keys or not all(isinstance(k, str) and k for k in keys):
            raise ToolArgumentError("keys must be a non-empty list of node keys")
        return ["nodes", "--", *keys]
    if tool == "hypermemory_timeline_write":
        options = _options([("--meta", _json_option(args, "meta", dict))])
        return ["timeline-write", *options, "--", _text(args, "summary", required=True)]
    raise ToolArgumentError(f"unknown HyperMemory tool {tool!r}")


# ── Provider ─────────────────────────────────────────────────────────────────


class HyperMemoryProvider(MemoryProvider):
    """Recall before every turn and persistence after every turn, through the hm CLI."""

    def __init__(self, settings_path: Path = SETTINGS_FILE) -> None:
        self._settings_path = settings_path
        self._settings: dict[str, Any] | None = None
        self._session_id = ""
        self._hermes_home = ""
        self._platform = "cli"
        self._write_enabled = True
        self._turn_number = 0
        self._turns_synced = 0
        self._recall_cache: tuple[tuple[str, str], str] | None = None
        self._user_profile_exists: bool | None = None
        self._usage_at_turn_start: tuple[str, dict[str, Any] | None] = ("", None)
        self._writer = Writer()

    @property
    def name(self) -> str:
        return PROVIDER_NAME

    # -- Activation --------------------------------------------------------

    def is_available(self) -> bool:
        settings = load_settings(self._settings_path)
        return settings is not None and resolve_hm(settings) is not None

    def initialize(self, session_id: str, **kwargs: Any) -> None:
        self._settings = load_settings(self._settings_path)
        if self._settings is None:
            logger.warning("HyperMemory: %s is missing or incomplete; rerun `hm setup hermes`", self._settings_path)
        self._session_id = session_id or ""
        self._hermes_home = str(kwargs.get("hermes_home") or "")
        self._platform = str(kwargs.get("platform") or "cli")
        # Cron and flush agents run synthetic prompts; their turns are not the user's.
        self._write_enabled = kwargs.get("agent_context", "primary") not in {"cron", "flush", "subagent"}

    def get_config_schema(self) -> list[dict[str, Any]]:
        return []  # configured by `hm setup hermes` and `hm login`

    def system_prompt_block(self) -> str:
        return SYSTEM_PROMPT

    # -- hm ----------------------------------------------------------------

    def _require_settings(self) -> dict[str, Any]:
        if self._settings is None:
            self._settings = load_settings(self._settings_path)
        if self._settings is None:
            raise HmFailure("unavailable", f"{self._settings_path} is missing or incomplete; rerun `hm setup hermes`")
        return self._settings

    def _hm(self, args: list[str], *, timeout_key: str) -> Any:
        settings = self._require_settings()
        return run_hm(settings, args, timeout=float(settings[timeout_key]))

    # -- Recall before the model answers -----------------------------------

    def on_turn_start(self, turn_number: int, message: str, **kwargs: Any) -> None:
        self._turn_number = int(turn_number or 0)
        self._usage_at_turn_start = (self._session_id, session_usage(self._hermes_home, self._session_id))

    def prefetch(self, query: str, *, session_id: str = "") -> str:
        text = (query or "").strip()
        if not text or is_lightweight(text):
            return ""
        cache_key = (session_id or self._session_id, text)
        if self._recall_cache is not None and self._recall_cache[0] == cache_key:
            return self._recall_cache[1]
        block = self._recall_block(text)
        self._recall_cache = (cache_key, block)
        return block

    def _recall_block(self, text: str) -> str:
        try:
            limit = int(self._require_settings()["max_recall_results"])
            data = self._hm(
                ["recall", f"--max-results={limit}", "--", text[:RECALL_QUERY_CHARS]], timeout_key="recall_timeout"
            )
        except HmFailure as exc:
            logger.warning("HyperMemory recall failed: %s", exc)
            if exc.kind == "auth":
                return f"HyperMemory recall was not run: {exc}. Ask the user to run `hm login`."
            return f"HyperMemory recall failed ({exc}). Call hypermemory_recall before relying on memory."
        results = data.get("results", data.get("nodes")) if isinstance(data, dict) else None
        if not isinstance(results, list):
            logger.warning("HyperMemory recall answered without a results list: %.200r", data)
            return "HyperMemory recall failed (hm answered without a results list). Call hypermemory_recall."
        items = [item for item in results if isinstance(item, dict)]
        if not items:
            return "HyperMemory recall for this message (run by the hypermemory provider): no matching memories."
        return (
            f"HyperMemory recall for this message (run by the hypermemory provider, top {min(len(items), limit)}; "
            "hypermemory_nodes gives full records):\n" + format_recall(items, limit)
        )

    def queue_prefetch(self, query: str, *, session_id: str = "") -> None:
        """No background prefetch: recall runs in prefetch() on the actual next message."""

    # -- Persistence after every turn --------------------------------------

    def sync_turn(
        self,
        user_content: str,
        assistant_content: str,
        *,
        session_id: str = "",
        messages: list[dict[str, Any]] | None = None,
    ) -> None:
        if not self._write_enabled or is_lightweight(user_content):
            return
        self._turns_synced += 1
        sequence = self._turn_number or self._turns_synced
        context, turn = split_turn(messages, user_content, assistant_content)
        sid = session_id or self._session_id
        started_in, before = self._usage_at_turn_start
        before = before if started_in == sid else None  # a session rotation mid-turn: estimate instead
        after = session_usage(self._hermes_home, sid) if before else None
        record = {
            "session_id": sid or "unknown",
            "turn_sequence": sequence,
            "user": user_content,
            "assistant": assistant_content,
            "tools": tool_names(turn),
            "input_chars": _chars(context),
            "output_chars": _chars(turn),
        }
        report = token_report(record, before, after)
        self._writer.submit(lambda: self.persist_turn(record, report))

    def persist_turn(self, record: dict[str, Any], report: dict[str, Any]) -> None:
        """Write the turn's timeline entry, then its token report. Each fails open on its own."""
        tools = record["tools"]
        summary = (
            f"Hermes turn {record['turn_sequence']} ({self._platform}). "
            f"User: {clip(redact(record['user']), TIMELINE_USER_CHARS)} "
            f"Assistant: {clip(redact(record['assistant']), TIMELINE_ASSISTANT_CHARS)}"
        )
        if tools:
            summary += f" Tools: {', '.join(sorted(set(tools)))}."
        meta = {
            "source": "hermes",
            "capture": "turn",
            "session_id": record["session_id"],
            "turn_sequence": record["turn_sequence"],
            "platform": self._platform,
        }
        try:
            self._hm(["timeline-write", f"--meta={json.dumps(meta)}", "--", summary], timeout_key="write_timeout")
        except HmFailure as exc:
            logger.warning("HyperMemory timeline-write failed: %s", exc)

        try:
            self._hm(["hm_tokens", "--", json.dumps(report)], timeout_key="write_timeout")
        except HmFailure as exc:
            logger.warning("HyperMemory hm_tokens failed: %s", exc)

    # -- Mirror built-in memory writes -------------------------------------

    @staticmethod
    def memory_key(target: str, content: str) -> str:
        digest = hashlib.sha256(f"{target}\n{content.strip()}".encode()).hexdigest()[:16]
        return f"{'preference' if target == 'user' else 'fact'}_hermes_{target}_{digest}"

    def on_memory_write(self, action: str, target: str, content: str, metadata: dict[str, Any] | None = None) -> None:
        if not self._write_enabled or action not in {"add", "replace", "remove"}:
            return
        old_text = (metadata or {}).get("old_text")
        self._writer.submit(lambda: self.mirror_memory_write(action, target, content, old_text))

    def _user_profile(self) -> bool:
        """Whether the user_profile node exists (asked once); mirrored nodes link to it."""
        if self._user_profile_exists is None:
            try:
                data = self._hm(
                    ["nodes", "--no-relationships", "--no-duplicates", "--", "user_profile"],
                    timeout_key="write_timeout",
                )
                nodes = data.get("nodes") if isinstance(data, dict) else None
                self._user_profile_exists = isinstance(nodes, dict) and "user_profile" in nodes
            except HmFailure as exc:
                logger.warning("HyperMemory could not look up user_profile: %s", exc)
                return False
        return self._user_profile_exists

    def mirror_memory_write(self, action: str, target: str, content: str, old_text: Any = None) -> None:
        if action in {"remove", "replace"}:
            old = old_text if isinstance(old_text, str) and old_text.strip() else ""
            old = old or (content if action == "remove" else "")
            if old:
                try:
                    self._hm(["forget", "--", self.memory_key(target, old)], timeout_key="write_timeout")
                except HmFailure as exc:
                    if exc.kind != "not_found":  # a node that was never mirrored: nothing to remove
                        logger.warning("HyperMemory forget failed: %s", exc)
        if action == "remove" or not content.strip():
            return
        node_type = "preference" if target == "user" else "fact"
        data = {"source": "hermes", "capture": "builtin_memory", "target": target, "session_id": self._session_id}
        argv = ["store", f"--type={node_type}", f"--data={json.dumps(data)}"]
        if self._user_profile():
            relationship = (
                "Hermes recorded this about the user in its built-in user profile memory"
                if target == "user"
                else "Hermes recorded this note for the user in its built-in agent memory"
            )
            argv.append(f"--rels={json.dumps([{'to_key': 'user_profile', 'relationship': relationship}])}")
        argv += ["--", self.memory_key(target, content), redact(content.strip())]
        try:
            self._hm(argv, timeout_key="write_timeout")
        except HmFailure as exc:
            logger.warning("HyperMemory store failed: %s", exc)

    # -- Session boundaries ------------------------------------------------

    def on_session_switch(
        self,
        new_session_id: str,
        *,
        parent_session_id: str = "",
        reset: bool = False,
        rewound: bool = False,
        **kwargs: Any,
    ) -> None:
        self._session_id = new_session_id or self._session_id
        self._recall_cache = None
        if reset:
            self._turn_number = 0
            self._turns_synced = 0

    def on_session_end(self, messages: list[dict[str, Any]]) -> None:
        if self._write_enabled and self._turns_synced:
            turns = self._turns_synced
            summary = (
                f"Hermes session ended ({turns} turn{'' if turns == 1 else 's'} recorded by this process, "
                f"{self._platform})."
            )
            meta = {"source": "hermes", "capture": "session_end", "session_id": self._session_id}
            self._writer.submit(lambda: self._session_end_entry(summary, meta))
        self._flush()

    def _session_end_entry(self, summary: str, meta: dict[str, Any]) -> None:
        try:
            self._hm(["timeline-write", f"--meta={json.dumps(meta)}", "--", summary], timeout_key="write_timeout")
        except HmFailure as exc:
            logger.warning("HyperMemory timeline-write failed: %s", exc)

    def _flush(self) -> None:
        settings = self._settings or load_settings(self._settings_path)
        timeout = float(settings["flush_timeout"]) if settings else 0.0
        if not self._writer.flush(timeout):
            logger.warning("HyperMemory: queued writes did not finish within %ss", timeout)

    def shutdown(self) -> None:
        self._flush()

    # -- Tools -------------------------------------------------------------

    def get_tool_schemas(self) -> list[dict[str, Any]]:
        return [dict(schema) for schema in TOOL_SCHEMAS]

    def handle_tool_call(self, tool_name: str, args: dict[str, Any], **kwargs: Any) -> str:
        try:
            argv = tool_argv(tool_name, args if isinstance(args, dict) else {})
        except ToolArgumentError as exc:
            return json.dumps({"error": str(exc)})
        timeout_key = "recall_timeout" if tool_name == "hypermemory_recall" else "write_timeout"
        try:
            return json.dumps(self._hm(argv, timeout_key=timeout_key))
        except HmFailure as exc:
            return json.dumps({"error": str(exc), "kind": exc.kind})

    # -- Self-test (`hermes hypermemory selftest`, used by `hm doctor`) -----

    def self_test(self) -> dict[str, Any]:
        """Read-only end-to-end check: settings, the hm executable, its version and one live recall."""
        result: dict[str, Any] = {"provider": PROVIDER_NAME, "plugin_dir": str(PLUGIN_DIR), "ok": False}
        settings = load_settings(self._settings_path)
        if settings is None:
            result["error"] = f"{self._settings_path} is missing or incomplete; rerun `hm setup hermes`"
            return result
        self._settings = settings
        result["hm_path"] = resolve_hm(settings)
        result["hm_path_recorded"] = settings["hm_path"]
        try:
            result["hm_version"] = (self._hm(["version"], timeout_key="recall_timeout") or {}).get("version")
            data = self._hm(
                ["recall", "--max-results=1", "--", "HyperMemory Hermes provider self-test"],
                timeout_key="recall_timeout",
            )
        except HmFailure as exc:
            result["error"] = str(exc)
            result["error_kind"] = exc.kind
            return result
        results = data.get("results", data.get("nodes")) if isinstance(data, dict) else None
        if not isinstance(results, list):
            result["error"] = "hm recall answered without a results list"
            return result
        result["recall_results"] = len(results)
        result["tools"] = [schema["name"] for schema in TOOL_SCHEMAS]
        result["ok"] = True
        return result


def register(ctx: Any) -> None:
    ctx.register_memory_provider(HyperMemoryProvider())
