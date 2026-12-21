"""Canonical hm_tokens CLI command."""

from __future__ import annotations

from typing import Any

import typer

from . import _client, _out, app, parse_json_option

# The `segments` property of hm_tokens in the memory API contract, verbatim
# (cli_tests/test_tokens_segments.py keeps the two identical). validate_segments below
# implements exactly the keywords this schema uses.
SEGMENTS_SCHEMA: dict[str, Any] = {
    "items": {
        "additionalProperties": True,
        "properties": {
            "category": {
                "enum": [
                    "reasoning",
                    "memory",
                    "doc_processing",
                    "automation",
                    "personal",
                    "chatting",
                    "research",
                    "design",
                    "calculations",
                    "coding",
                    "planning",
                    "productivity",
                    "writing",
                    "unmatched",
                ],
                "title": "Category",
                "type": "string",
            },
            "weight": {"maximum": 100, "minimum": 1, "title": "Weight", "type": "integer"},
        },
        "required": ["category", "weight"],
        "type": "object",
    },
    "title": "Segments",
    "type": "array",
}

SEGMENTS_HINT = 'expected a list like [{"category": "coding", "weight": 70}, {"category": "memory", "weight": 30}]'


def validate_segments(value: Any) -> list[str]:
    """Problems with `value` under SEGMENTS_SCHEMA; empty when it conforms."""
    if not isinstance(value, list):
        return [f"segments must be an array, got {type(value).__name__}"]
    items = SEGMENTS_SCHEMA["items"]
    category_schema = items["properties"]["category"]
    weight_schema = items["properties"]["weight"]
    problems = []
    for index, item in enumerate(value):
        where = f"segments[{index}]"
        if not isinstance(item, dict):
            problems.append(f"{where} must be an object, got {type(item).__name__}")
            continue
        problems.extend(f"{where} is missing {name!r}" for name in items["required"] if name not in item)
        if "category" in item:
            category = item["category"]
            if not isinstance(category, str) or category not in category_schema["enum"]:
                problems.append(f"{where}.category {category!r} is not one of {', '.join(category_schema['enum'])}")
        if "weight" in item:
            weight = item["weight"]
            if isinstance(weight, bool) or not isinstance(weight, int):
                problems.append(f"{where}.weight must be an integer, got {weight!r}")
            elif not weight_schema["minimum"] <= weight <= weight_schema["maximum"]:
                problems.append(
                    f"{where}.weight {weight} is outside {weight_schema['minimum']}..{weight_schema['maximum']}"
                )
    return problems


COUNTED_BY_HOOK = (
    "Not sent: the Stop hook of `hm setup` reports this session's exact token usage, "
    "and an estimate would count the same work twice."
)
SPLIT_KEPT = (
    "The split of this turn's work is saved. The Stop hook sends it with the exact token counts from Codex's "
    "own log when the turn ends."
)
# Counts that were measured, not guessed, are always sent.
MEASURED = ("client_exact", "provider_actual")


def _left_to_the_hook(payload: dict[str, Any]) -> dict[str, Any] | None:
    """The answer when the Stop hook reports this session's tokens itself, else None.

    In Codex the report is also how the agent says what its work was, so its split is kept for the
    hook. The Claude Code hook reads the split from the memory writer's dispatch instead.
    """
    from ..setup import hooks, usage

    session_id = payload.get("session_id")
    if payload.get("measurement_quality") in MEASURED or not isinstance(session_id, str):
        return None
    if hooks.counts_tokens("codex", session_id):
        problems = usage.split_problems(payload.get("segments"))
        if problems:
            raise typer.BadParameter(f"{'; '.join(problems)}; {SEGMENTS_HINT}", param_hint="REPORT")
        hooks.keep_split(session_id, payload["segments"])
        return {"recorded": True, "reason": SPLIT_KEPT}
    if hooks.counts_tokens("claude", session_id):
        return {"recorded": False, "reason": COUNTED_BY_HOOK}
    return None


def prepare_report(payload: dict[str, Any]) -> dict[str, Any]:
    """The report, refused locally (a usage error, not a 4xx) when `segments` is malformed."""
    if "segments" in payload:
        problems = validate_segments(payload["segments"])
        if problems:
            raise typer.BadParameter(f"{'; '.join(problems)}; {SEGMENTS_HINT}", param_hint="REPORT")
    return payload


@app.command(
    "hm_tokens",
    epilog="""[bold]Examples[/bold]
  hm hm_tokens @turn-report.json
  hm hm_tokens '{"ai_tool":"claude-code","provider":"anthropic","model":"claude-opus-4",
                 "session_id":"s1","turn_sequence":3,"measurement_quality":"self_estimated",
                 "segments":[{"category":"coding","weight":80},{"category":"memory","weight":20}]}'

[bold]segments[/bold] is a list of {"category", "weight"} objects; any other shape
(a string, a {"coding": 80} map) is refused locally with the reason.""",
)
def hm_tokens(report: str = typer.Argument(..., help="JSON report object, or @path/to/report.json")) -> None:
    """Report token usage; agents do this by themselves. All hm_tokens fields pass through.

    In a Claude Code or Codex session whose exact usage the hooks of `hm setup` report, an
    estimate would count the same work twice, so it is not sent. In Codex, {"session_id",
    "segments"} is enough: it says how the turn's work splits.
    """
    payload = prepare_report(parse_json_option(report, "REPORT", expect=dict))
    answer = _left_to_the_hook(payload)
    if answer is not None:
        _out(answer)
        return
    client = _client()
    try:
        _out(client.hm_tokens(payload))
    finally:
        client.close()
