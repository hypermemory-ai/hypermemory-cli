"""Exact token usage of a Claude Code or Codex conversation, counted from the agent's own log.

Both write every model call to the conversation's JSONL log with the token counts the API
returned, and each subagent's calls to a file of its own. The Stop hook adds up the calls
since the last turn it counted and sends one `client_exact` report per model, so no model
has to estimate its own usage.

- Claude Code: the `usage` of each assistant message in the transcript; subagents next to it.
- Codex (the command line and the ChatGPT app): the `token_usage_record` entries of the
  rollout files, one per model call, which Codex writes since 0.155. They name the model and
  include the calls that compact a long conversation. The running total in `token_count`
  leaves those out (github.com/openai/codex/issues/47003).

Reports wait in the session's hook state until the server has answered them. A report is
fixed once it is counted and keeps its `turn_sequence`, which the server identifies it by,
so one that is sent again after a lost answer is recorded once.

Only numbers, model names and times leave this module; no message text does. The counting
rules are those of the Claude plugin's hooks/usage.py (hm-plugins-claude).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

# How the reports name each agent: (ai_tool, provider).
CLAUDE = ("claude_code", "anthropic")
CODEX = ("codex", "openai")
# Entries Claude Code writes itself (errors, notices) carry this model name and no tokens.
SYNTHETIC_MODEL = "<synthetic>"
# Room for the model's position in a span's report numbers (see reports).
MODELS_MAX = 10
# Work the writer dispatch did not classify.
UNCLASSIFIED = [{"category": "unmatched", "weight": 100}]
# The memory writer's own work, and the conversation waking up because it finished.
MEMORY_WORK = [{"category": "memory", "weight": 100}]

# The dispatch's "segments: coding 70, memory 30" line, and one of its pairs.
_SEGMENTS_LINE = re.compile(r"^[ \t]*segments[ \t]*:[ \t]*(.+?)[ \t]*$", re.M | re.I)
_SEGMENT = re.compile(r"([a-z_]+) (\d+)")


def parse_time(stamp: str) -> datetime:
    """An RFC 3339 time; Python before 3.11 does not read the Z suffix."""
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def read_jsonl(path: str | Path) -> list[dict[str, Any]]:
    """A transcript's entries; a line still being written is skipped."""
    entries = []
    with open(path, encoding="utf-8") as transcript:
        for line in transcript:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict):
                entries.append(entry)
    return entries


# One model call: when it was made, its model and the token counts the API returned.
Call = tuple[datetime, str, dict[str, Any]]


def model_calls(entries: list[dict[str, Any]], after: datetime, until: datetime | None = None) -> dict[str, Call]:
    """{message id: call} of the model calls after `after`, up to `until`.

    One call is written as several lines, one per content block, each with the call's full
    usage, so a call counts once, at its first line. A call whose first line is already
    counted is not counted again for its later lines.
    """
    calls: dict[str, Call] = {}
    counted = set()
    for entry in entries:
        message = entry.get("message") or {}
        if entry.get("type") != "assistant" or not message.get("usage") or not entry.get("timestamp"):
            continue
        if message.get("model") == SYNTHETIC_MODEL or message["id"] in calls:
            continue
        stamp = parse_time(entry["timestamp"])
        if stamp <= after:
            counted.add(message["id"])
        elif message["id"] not in counted and (until is None or stamp <= until):
            calls[message["id"]] = (stamp, message["model"], message["usage"])
    return calls


def _claude_counts(usage: dict[str, Any]) -> dict[str, int]:
    """Anthropic's counts as hm_tokens takes them: input is all text the model saw for the first time.

    Claude Code writes nearly every new message, file and command result to the cache as it is
    sent, so Anthropic's own `input_tokens` holds only the few that were not. Both are new input,
    as in Codex's counts; only what is read again from the cache is cache. Thinking is part of
    the output and named apart in its details, which logs from before Claude Code wrote them lack.
    """
    return {
        "input_tokens": (usage.get("input_tokens") or 0) + (usage.get("cache_creation_input_tokens") or 0),
        "output_tokens": usage.get("output_tokens") or 0,
        "cache_tokens": usage.get("cache_read_input_tokens") or 0,
        "reasoning_tokens": (usage.get("output_tokens_details") or {}).get("thinking_tokens") or 0,
    }


def subagent_transcripts(transcript_path: str) -> list[Path]:
    """The transcripts of the subagents this conversation started."""
    return sorted(Path(transcript_path).with_suffix("").glob("subagents/**/*.jsonl"))


def split_problems(segments: Any) -> list[str]:
    """What keeps `segments` from being the whole split of a turn; empty when it is one."""
    from ..commands.tokens import validate_segments

    problems = validate_segments(segments)
    if problems:
        return problems
    if len({segment["category"] for segment in segments}) != len(segments):
        problems.append("a category is named twice")
    if sum(segment["weight"] for segment in segments) != 100:
        problems.append("the weights do not total 100")
    return problems


def parse_segments(text: str) -> tuple[list[dict[str, Any]] | None, str | None]:
    """(segments, problem) of a dispatch's `segments:` line, e.g. "coding 70, memory 30"."""
    line = _SEGMENTS_LINE.search(text)
    if line is None:
        return None, "the writer dispatch has no segments line"
    pairs = [_SEGMENT.fullmatch(part.strip()) for part in line.group(1).split(",")]
    if not all(pairs):
        return None, f"segments {line.group(1)!r} is not a list like coding 70, memory 30"
    segments = [{"category": pair[1], "weight": int(pair[2])} for pair in pairs if pair is not None]
    problems = split_problems(segments)
    return (None, "; ".join(problems)) if problems else (segments, None)


@dataclass(frozen=True)
class Span:
    """The model calls of one or more turns, ready to report."""

    through: datetime  # the last counted call; the next span starts after it
    reports: list[dict[str, Any]]


def count(
    entries: list[dict[str, Any]],
    transcript_path: str,
    session_id: str,
    after: datetime,
    segments: list[dict[str, Any]],
) -> Span | None:
    """The reports for every model call of a Claude Code conversation after `after`, or None when there was none.

    The span ends at the main conversation's last call. Calls of subagents still running
    after it belong to the next span.
    """
    calls = model_calls(entries, after)
    if not calls:
        return None
    through = max(stamp for stamp, _, _ in calls.values())
    for path in subagent_transcripts(transcript_path):
        for message_id, call in model_calls(read_jsonl(path), after, until=through).items():
            calls.setdefault(message_id, call)
    counted = [(stamp, model, _claude_counts(usage)) for stamp, model, usage in calls.values()]
    return _span(CLAUDE, counted, through, session_id, segments)


def _span(
    agent: tuple[str, str],
    calls: list[tuple[datetime, str, dict[str, int]]],
    through: datetime,
    session_id: str,
    segments: list[dict[str, Any]],
) -> Span:
    """One report per model over `calls`, whose counts are in the fields of hm_tokens."""
    totals: dict[str, dict[str, int]] = {}
    for _, model, counts in calls:
        total = totals.setdefault(model, dict.fromkeys(counts, 0))
        for name, value in counts.items():
            total[name] += value
    if len(totals) > MODELS_MAX:
        raise ValueError(f"one turn used {len(totals)} models; at most {MODELS_MAX} can be reported")
    # The span's start in milliseconds, with the model's position as the last digit: spans of one
    # conversation never share a start, so no two reports share a number.
    first = int(min(stamp for stamp, _, _ in calls).timestamp() * 1000) * MODELS_MAX
    ai_tool, provider = agent
    return Span(
        through=through,
        reports=[
            {
                "ai_tool": ai_tool,
                "provider": provider,
                "model": model,
                "session_id": session_id,
                "turn_sequence": first + position,
                **totals[model],
                "cache_accounting": "separate",
                "measurement_quality": "client_exact",
                "segments": segments,
            }
            for position, model in enumerate(sorted(totals))
        ],
    )


# ── Codex ────────────────────────────────────────────────────────────────────


def _codex_counts(usage: dict[str, Any]) -> dict[str, int]:
    """OpenAI's counts as hm_tokens takes them: its input includes the cached part, and its output
    the reasoning. The same split as the plugin's token listener (hm-plugins-openai)."""
    cached = usage["cached_input_tokens"]
    return {
        "input_tokens": usage["input_tokens"] - cached,
        "output_tokens": usage["output_tokens"],
        "cache_tokens": cached,
        "reasoning_tokens": usage["reasoning_output_tokens"],
    }


def codex_calls(
    entries: list[dict[str, Any]], session_id: str, after: datetime, until: datetime | None = None
) -> dict[str, Call]:
    """{response id: call} of the session's model calls after `after`, up to `until`.

    A forked conversation's file also holds the records of the one it came from; those carry
    the other session's id and are not counted again.
    """
    calls: dict[str, Call] = {}
    model = None
    for entry in entries:
        body = entry.get("payload")
        if not isinstance(body, dict):
            continue
        if entry.get("type") == "turn_context":
            model = body.get("model")
        if entry.get("type") != "token_usage_record" or body["session_id"] != session_id:
            continue
        stamp = parse_time(entry["timestamp"])
        if stamp > after and (until is None or stamp <= until):
            # Codex names the model in the record since 0.175; before, the turn's settings have it.
            called = body.get("model") or model
            if not called:
                raise ValueError("Codex recorded a model call without its model")
            calls[body["response_id"]] = (stamp, called, body["usage"])
    return calls


def codex_turn_recorded(entries: list[dict[str, Any]]) -> bool:
    """Whether the usage of the last model call is in the log: it follows the call's own output."""
    for entry in reversed(entries):
        if entry.get("type") == "token_usage_record":
            return True
        if entry.get("type") == "response_item":
            return False
    return False


def codex_subagent_rollouts(home: Path, session_id: str, after: datetime) -> list[Path]:
    """The rollout files of the subagents that worked for this session after `after`.

    Codex keeps every conversation in the same dated folders. A file that was not written to since
    then is skipped unread, and of the others only the first line, which says whose it is, is read.
    """
    found = []
    for folder in (home / "sessions", home / "archived_sessions"):
        for path in folder.rglob("rollout-*.jsonl"):
            if path.stat().st_mtime < after.timestamp():
                continue
            with path.open(encoding="utf-8") as rollout:
                try:
                    meta = json.loads(rollout.readline()).get("payload") or {}
                except ValueError:  # a file that was only just created
                    continue
            if meta.get("session_id") == session_id and meta.get("id") != session_id:
                found.append(path)
    return sorted(found)


def count_codex(
    entries: list[dict[str, Any]], home: Path, session_id: str, after: datetime, segments: list[dict[str, Any]]
) -> Span | None:
    """`count` for a Codex conversation."""
    calls = codex_calls(entries, session_id, after)
    if not calls:
        return None
    through = max(stamp for stamp, _, _ in calls.values())
    for path in codex_subagent_rollouts(home, session_id, after):
        calls.update(codex_calls(read_jsonl(path), session_id, after, until=through))
    counted = [(stamp, model, _codex_counts(usage)) for stamp, model, usage in calls.values()]
    return _span(CODEX, counted, through, session_id, segments)
