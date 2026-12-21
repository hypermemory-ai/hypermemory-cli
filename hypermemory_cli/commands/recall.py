"""Read commands: overview, recall, find, nodes, relationships."""

from __future__ import annotations

import sys
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.markup import escape

from .. import org_memory, output, projects
from ..errors import ExitCode, HyperMemoryError
from . import READ_ORG_HELP, _client, _out, app, read_target


@app.command(
    epilog="""[bold]Examples[/bold]
  hm overview
  hm overview --org org_123
  hm --json overview | jq '.nodes'""",
)
def overview(
    org: str | None = typer.Option(None, "--org", help=READ_ORG_HELP, show_default=False),
):
    """Show memory graph statistics: node counts, types, and top nodes.

    Returns a JSON object with graph-wide stats including total nodes,
    total relationships, node type distribution, and the most-connected
    nodes. Useful for a quick status check at the start of a session.
    """
    _out(_client().overview(organization_id=read_target(org)))


def _organization_for_recall(org: str | None) -> str | None:
    """--org when given, else this project's `hm org use` binding, else None (nothing sent)."""
    if org is not None:
        if not org.strip():
            raise typer.BadParameter("must be an organization id or 'none'", param_hint="--org")
        return org.strip()
    binding = projects.binding_for(projects.project_root())
    return binding.organization_id if binding is not None else None


def _org_memory(data: Any) -> org_memory.OrgMemory | None:
    try:
        return org_memory.from_recall(data)
    except org_memory.OrgMemoryError as exc:
        raise HyperMemoryError(
            f"the server's recall answer has a malformed organization_memory: {exc}",
            exit_code=ExitCode.ERROR,
            code="malformed_response",
        ) from exc


def _notice(memory: org_memory.OrgMemory) -> str | None:
    if memory.status == "selection_required":
        return org_memory.selection_notice(memory.organizations)
    if memory.status == "failed":
        return org_memory.failure_notice(memory)
    return None


def _render_recall(data: dict, memory: org_memory.OrgMemory) -> None:
    """Terminal view for an organization member: own results, then the organization's under its name."""
    console = Console()
    console.print_json(data={k: v for k, v in data.items() if k != "organization_memory"})
    console.print()
    if memory.status == "included":
        console.rule(f"[bold]Organization memory: {escape(memory.name or '')}[/bold] ({memory.count} results)")
        console.print_json(data=memory.results)
    elif memory.status == "selected_graph":
        console.rule(f"[bold]Organization memory: {escape(memory.name or '')}[/bold]")
        console.print("This credential's graph is the organization's graph: the results above are its memory.")
    elif memory.status == "excluded":
        console.print("[dim]Organization memory: not included (organization set to none for this recall).[/dim]")
    else:
        colour = "yellow" if memory.status == "selection_required" else "red"
        console.print(f"[{colour}]{escape(_notice(memory) or '')}[/{colour}]")


@app.command(
    epilog="""[bold]Examples[/bold]
  hm recall "authentication decisions"
  hm recall "Alice backend" --max-results 5
  hm recall "^decision_" --force-regex
  hm recall "pricing policy" --org none
  hm --json recall "redis caching" | jq '.results[].key'
  hm --json recall "onboarding" | jq '.organization_memory.results[].key'""",
)
def recall(
    query: str = typer.Argument(
        ...,
        help="Natural language query, keywords, or regex pattern.",
        show_default=False,
    ),
    max_results: int | None = typer.Option(
        None,
        "--max-results",
        "-n",
        help="Maximum results to return (server default 10).",
    ),
    force_regex: bool = typer.Option(
        False,
        "--force-regex",
        help="Treat the query as a regular expression.",
    ),
    session_id: str | None = typer.Option(
        None,
        "--session-id",
        help="Session id to scope session-aware ranking (server default 'default').",
    ),
    org: str | None = typer.Option(
        None,
        "--org",
        help=(
            "Organization whose memory to include: one of your organization ids (`hm org list`), or 'none' "
            "for personal memory only. Default: this project's `hm org use` binding; an unbound project sends "
            "none, and the server then includes your organization only when you belong to exactly one."
        ),
        show_default=False,
    ),
):
    """Search memory by natural language, keywords, or regex.

    Performs hybrid search (semantic + keyword) across all stored nodes.
    Returns matching nodes ranked by relevance, including their keys,
    descriptions, types, and relationship counts.

    Organization members also get `organization_memory`: their
    organization's matching nodes (status included), or why there are
    none (selection_required, excluded, selected_graph, failed).
    """
    organization_id = _organization_for_recall(org)
    data = _client().recall(
        query,
        max_results=max_results,
        force_regex=True if force_regex else None,
        session_id=session_id,
        organization_id=organization_id,
    )
    memory = _org_memory(data)
    _out(data, human=None if memory is None else lambda d: _render_recall(d, memory))
    if memory is not None and not output.json_mode() and not sys.stdout.isatty():
        # Piped human output is the server JSON; the notice reaches the reader on stderr, unwrapped.
        notice = _notice(memory)
        if notice:
            typer.echo(notice, err=True)


@app.command(
    epilog="""[bold]Examples[/bold]
  hm find person_alice
  hm find component_redis --depth 3
  hm find tech_redis --query "caching architecture" --max 20
  hm find person_alice --relationship-pattern "works_at" --lens "organizational\"""",
)
def find(
    key: str = typer.Argument(
        ...,
        help="Starting node key for graph traversal.",
        show_default=False,
    ),
    max_depth: int = typer.Option(
        None,
        "--depth",
        "-n",
        help="Maximum traversal depth (default: server decides).",
    ),
    query: str | None = typer.Option(
        None,
        "--query",
        "-q",
        help="Query to guide traversal strategy selection.",
    ),
    max_nodes: int = typer.Option(
        50,
        "--max",
        "-m",
        help="Maximum nodes to return (default 50, max 500).",
    ),
    relationship_pattern: str | None = typer.Option(
        None,
        "--relationship-pattern",
        "--rel",
        "-r",
        help="Filter by relationship text (e.g. 'depends_on', 'works_at').",
    ),
    lens: str | None = typer.Option(
        None,
        "--lens",
        help="Apply a traversal lens to filter by perspective.",
    ),
    session_id: str | None = typer.Option(
        None,
        "--session-id",
        help="Session id for session-scoped traversal (server default 'default').",
    ),
    org: str | None = typer.Option(None, "--org", help=READ_ORG_HELP, show_default=False),
):
    """Traverse the graph from a starting node to find related nodes.

    Walks outward from the given node along relationships, returning all
    reachable nodes up to the specified depth. Automatically selects the
    best traversal strategy (type-boosted, chain, or relevance-decay)
    based on the query and parameters.
    """
    _out(
        _client().find_related(
            key,
            max_depth=max_depth,
            query=query,
            max_nodes=max_nodes,
            relationship_pattern=relationship_pattern,
            lens=lens,
            session_id=session_id,
            organization_id=read_target(org),
        )
    )


@app.command(
    epilog="""[bold]Examples[/bold]
  hm nodes person_alice tech_redis
  hm nodes person_alice --no-relationships
  hm nodes fact_old --no-duplicates
  hm nodes project_api --relationship-detail full --participant-limit 100
  hm nodes person_alice --enrichment-history --session-relationships""",
)
def nodes(
    keys: Annotated[
        list[str],
        typer.Argument(
            help="One or more exact node keys to inspect.",
            show_default=False,
        ),
    ],
    include_relationships: Annotated[
        bool,
        typer.Option(
            "--relationships/--no-relationships",
            help="Include connected binary edges and hyperedges.",
        ),
    ] = True,
    include_duplicates: Annotated[
        bool,
        typer.Option(
            "--duplicates/--no-duplicates",
            help="Include duplicate records sharing each key.",
        ),
    ] = True,
    relationship_detail: Annotated[
        str | None,
        typer.Option(
            "--relationship-detail",
            help="Relationship detail level: summary (server default) or full.",
        ),
    ] = None,
    participant_limit: Annotated[
        int | None,
        typer.Option(
            "--participant-limit",
            min=0,
            max=100,
            help="Maximum hyperedge participants per edge, 0-100 (server default 20).",
        ),
    ] = None,
    include_enrichment_history: Annotated[
        bool | None,
        typer.Option(
            "--enrichment-history/--no-enrichment-history",
            help="Include each node's enrichment history (server default: no).",
            show_default=False,
        ),
    ] = None,
    include_session_relationships: Annotated[
        bool | None,
        typer.Option(
            "--session-relationships/--no-session-relationships",
            help="Include session (chat_*) relationships (server default: no).",
            show_default=False,
        ),
    ] = None,
    org: Annotated[
        str | None,
        typer.Option("--org", help=READ_ORG_HELP, show_default=False),
    ] = None,
):
    """Fetch full, untruncated details for known node keys.

    Use `hm recall` to discover keys, then `hm nodes` to hydrate the exact
    nodes with complete stored data and relationship records.
    """
    if relationship_detail is not None and relationship_detail not in ("summary", "full"):
        raise typer.BadParameter("must be 'summary' or 'full'", param_hint="--relationship-detail")
    _out(
        _client().get_nodes(
            keys,
            include_relationships=include_relationships,
            include_duplicates=include_duplicates,
            relationship_detail=relationship_detail,
            participant_limit=participant_limit,
            include_enrichment_history=include_enrichment_history,
            include_session_relationships=include_session_relationships,
            organization_id=read_target(org),
        )
    )


@app.command(
    epilog="""[bold]Examples[/bold]
  hm relationships person_alice
  hm --json relationships component_redis | jq '.binary_edges[].relationship'
  hm --json relationships project_api | jq '.hyperedges[].participants[].node_key'

  To filter by relationship text, use `hm find KEY --relationship-pattern TEXT`.""",
)
def relationships(
    key: str = typer.Argument(
        ...,
        help="Node key to list relationships for.",
        show_default=False,
    ),
):
    """List every binary edge and hyperedge connected to a node.

    Returns {key, binary_edges[{edge_id, relationship, direction,
    description, in_node, out_node}], hyperedges[{hyperedge_id,
    relationship, description, participants[{node_key, role, ordinal}],
    participants_truncated}], truncated}. A missing node exits 5.
    """
    _out(_client().get_relationships(key))
