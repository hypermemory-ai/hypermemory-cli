"""Timeline commands: timeline, timeline-write."""

from __future__ import annotations

import typer

from . import _client, _out, app, parse_json_option
from .tokens import SEGMENTS_HINT, validate_segments


@app.command(
    epilog="""[bold]Periods[/bold]  1h, 3h, 6h, 12h, 24h, 7d, 14d, 30d, 90d, 1y

[bold]Examples[/bold]
  hm timeline --period 24h
  hm timeline --query "authentication"
  hm timeline --node tech_redis
  hm timeline --start "2025-02-09T15:00" --end "2025-02-09T16:00"
  hm --json timeline --period 7d --limit 20 | jq '.events[].summary'""",
)
def timeline(
    query: str | None = typer.Option(
        None,
        "--query",
        "-q",
        help="Search text within timeline entries.",
    ),
    node_key: str | None = typer.Option(
        None,
        "--node",
        "-n",
        help="Filter events related to a specific node key.",
    ),
    period: str | None = typer.Option(
        None,
        "--period",
        "-p",
        help="Lookback period: 1h, 3h, 6h, 12h, 24h, 7d, 14d, 30d, 90d, 1y.",
    ),
    start: str | None = typer.Option(
        None,
        "--start",
        help="Start of time range (ISO 8601, e.g. 2025-02-09T15:00).",
    ),
    end: str | None = typer.Option(
        None,
        "--end",
        help="End of time range (ISO 8601, e.g. 2025-02-09T16:00).",
    ),
    limit: int = typer.Option(
        50,
        "--limit",
        "-l",
        help="Maximum events to return (default 50, max 200).",
    ),
):
    """Recall events from your activity timeline.

    The timeline is a chronological diary of all actions performed by you
    and your agents. Use it to recover lost context, understand what
    happened at a specific time, or get extra detail about a node.

    Without any filters, returns the most recent 50 events.
    """
    _out(
        _client().timeline(
            query=query,
            node_key=node_key,
            period=period,
            start=start,
            end=end,
            limit=limit,
        )
    )


@app.command(
    name="timeline-write",
    epilog="""[bold]Examples[/bold]
  hm timeline-write "Decided to use JWT instead of sessions"
  hm timeline-write "Deployed v2.3 to production" --meta '{"release":"2.3","env":"prod"}'
  hm timeline-write "Fixed the login bug" --usage @usage.json --segments '[{"category":"coding","weight":100}]'

[bold]--usage[/bold] records exact token counts with the entry. It is for clients that read them from their
own log: {"ai_tool", "provider", "session_id", "from", "through", "models": [{"model", "input_tokens",
"output_tokens", "cache_tokens"}]}, with RFC 3339 times. The answer's usage_recorded confirms the counts;
usage_error says the entry was written without them. The hooks of `hm setup claude` and `hm setup
codex` report exact counts themselves and need neither option.""",
)
def timeline_write(
    summary: str = typer.Argument(
        ...,
        help="What to record — a plain-language summary of the event.",
        show_default=False,
    ),
    meta: str | None = typer.Option(
        None,
        "--meta",
        "-m",
        help="Optional JSON object of structured metadata for the entry (or @file.json).",
    ),
    usage: str | None = typer.Option(
        None,
        "--usage",
        help="Exact token counts from the client's own log, as a JSON object (or @file.json). Not for estimates.",
    ),
    segments: str | None = typer.Option(
        None,
        "--segments",
        help="How the counted work splits by category, as a JSON list (or @file.json). Only with --usage.",
    ),
):
    """Write a manual entry to the activity timeline.

    Most timeline entries are recorded automatically when you use tools.
    Use this command for decisions, milestones, or context notes that
    aren't captured by other operations.
    """
    split = parse_json_option(segments, "--segments", expect=list)
    if split is not None:
        # Without usage there is nothing to classify, and the server would drop the split unseen.
        if usage is None:
            raise typer.BadParameter("needs --usage", param_hint="--segments")
        problems = validate_segments(split)
        if problems:
            raise typer.BadParameter(f"{'; '.join(problems)}; {SEGMENTS_HINT}", param_hint="--segments")
    entry = _client().timeline_write(
        summary,
        meta=parse_json_option(meta, "--meta", expect=dict),
        segments=split,
        usage=parse_json_option(usage, "--usage", expect=dict),
    )
    from ..setup import hooks

    try:
        hooks.note_timeline_written()
    except OSError as exc:
        # The entry is written; only the Codex Stop hook will not know it.
        typer.echo(f"The entry was written, but the HyperMemory Stop hook could not be told: {exc}", err=True)
    _out(entry)
