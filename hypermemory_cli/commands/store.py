"""Write commands: store, update, forget, ingest, relate."""

from __future__ import annotations

import typer

from . import _client, _out, app, parse_json_option

_TYPES = (
    "user, person, organization, component, event, decision, concept,"
    " artifact, project, technology, preference, fact, skill,"
    " rule, procedure, process, goal"
)


@app.command(
    epilog=(
        f"[bold]Node Types[/bold]  {_TYPES}\n\n"
        "[bold]Key Format[/bold]   {type}_{name}"
        " — e.g. decision_jwt_auth, pref_dark_mode\n\n"
        "[bold]Examples[/bold]\n"
        '  hm store decision_jwt "We chose JWT for auth"'
        " --type decision\n"
        '  hm store person_alice "Alice, senior backend'
        ' engineer at Acme" --type person\n'
        "  hm store component_redis"
        ' "Redis used for caching and rate limiting"'
        " --type component \\\n"
        "    --data"
        ' \'{"version": "7.2", "host":'
        ' "cache.internal"}\'\n'
        "  hm store event_launch"
        ' "Product launched on 2025-03-01"'
        " --type event \\\n"
        "    --rels"
        ' \'[{"from_key":"person_alice",'
        '"to_key":"event_launch",'
        '"relationship":"Alice led the'
        " product launch\"}]'\n"
        '  hm store artifact_spec "Q3 spec" --type artifact'
        ' --asset FILE_ID --search-text "q3 spec roadmap"'
    ),
)
def store(
    key: str = typer.Argument(
        ...,
        help="Unique node key (e.g. decision_jwt_auth, person_alice).",
        show_default=False,
    ),
    description: str = typer.Argument(
        ...,
        help="What to remember — a plain-language description of this node.",
        show_default=False,
    ),
    node_type: str | None = typer.Option(
        None,
        "--type",
        "-t",
        help=f"Node type: {_TYPES}. Omit to let the server classify.",
    ),
    data: str | None = typer.Option(
        None,
        "--data",
        "-d",
        help='Optional JSON object of metadata: \'{"version":"2.0"}\' (or @file.json).',
    ),
    relationships: str | None = typer.Option(
        None,
        "--rels",
        "-r",
        help="Optional JSON array of relationships to create alongside the node (or @file.json).",
    ),
    assets: list[str] | None = typer.Option(
        None,
        "--asset",
        "-a",
        help="Asset reference (uploaded file id or URL) to attach; repeatable.",
    ),
    search_text: str | None = typer.Option(
        None,
        "--search-text",
        help="Extra text indexed for search (not shown as the description).",
    ),
    session_id: str | None = typer.Option(
        None,
        "--session-id",
        help="Session id the node is recorded under (server default 'default').",
    ),
    if_exists: str | None = typer.Option(
        None,
        "--if-exists",
        help=(
            "When the key already exists: update (server default) changes only the fields you send, "
            "keep leaves the node as it is (relationships are still added), error refuses."
        ),
        show_default=False,
    ),
):
    """Store a new memory node in the graph.

    Creates a uniquely-keyed node with a description and type. Optionally
    attach structured metadata (--data), assets (--asset), and create
    relationships to other nodes in the same call (--rels).
    """
    if if_exists is not None and if_exists not in ("update", "keep", "error"):
        raise typer.BadParameter("must be 'update', 'keep' or 'error'", param_hint="--if-exists")
    parsed_data = parse_json_option(data, "--data", expect=dict)
    parsed_rels = parse_json_option(relationships, "--rels", expect=list)
    _out(
        _client().store(
            key,
            description,
            node_type,
            data=parsed_data,
            relationships=parsed_rels,
            assets=assets or None,
            search_text=search_text,
            session_id=session_id,
            if_exists=if_exists,
        )
    )


@app.command(
    epilog="""[bold]WARNING[/bold]  Ingest creates nodes but does NOT reliably create edges.
  Always run `hm orphans --limit 20` after each ingest and handle new orphans.

[bold]Examples[/bold]
  hm ingest "Alice and Bob decided to use Redis for session caching" --context "team standup"
  hm ingest "The deployment pipeline uses Docker and Hetzner" --context "infra review\"""",
)
def ingest(
    text: str = typer.Argument(
        ...,
        help="Text block containing multiple facts, entities, or decisions.",
        show_default=False,
    ),
    context: str | None = typer.Option(
        None,
        "--context",
        "-c",
        help="Context label (e.g. 'team meeting', 'code review').",
    ),
):
    """Ingest free-form text and auto-extract nodes and relationships.

    The server identifies entities, decisions, and concepts in the text,
    creates nodes for each, and links them with appropriate relationships.

    WARNING: Ingest frequently produces orphan nodes (no edges). Always run
    `hm orphans --limit 20` after each call and connect or delete orphans.
    """
    _out(_client().ingest(text, context=context))


def _target(key: str | None, edge_id: str | None, edge_version: int | None) -> None:
    """Exactly one of KEY / --edge-id; --edge-version only with --edge-id."""
    if (key is None) == (edge_id is None):
        raise typer.BadParameter("give either a node KEY or --edge-id, not both", param_hint="KEY / --edge-id")
    if edge_version is not None and edge_id is None:
        raise typer.BadParameter("requires --edge-id", param_hint="--edge-version")


@app.command(
    epilog="""[bold]Examples[/bold]
  hm update person_alice --desc "Alice, now VP of Engineering at Acme"
  hm update component_redis --type artifact --data '{"version":"7.4"}'
  hm update artifact_spec --asset FILE_ID --search-text "q3 spec"
  hm update --edge-id EDGE_ENTITY_ID --desc "API caches sessions in Redis" --edge-version 3""",
)
def update(
    key: str | None = typer.Argument(
        None,
        help="Key of the existing node to update (omit when using --edge-id).",
        show_default=False,
    ),
    description: str | None = typer.Option(
        None,
        "--description",
        "--desc",
        help="New description to replace the existing one.",
    ),
    node_type: str | None = typer.Option(
        None,
        "--type",
        "-t",
        help="New node type.",
    ),
    data: str | None = typer.Option(
        None,
        "--data",
        "-d",
        help="New JSON object of metadata (replaces existing metadata; or @file.json).",
    ),
    assets: list[str] | None = typer.Option(
        None,
        "--asset",
        "-a",
        help="Asset reference (uploaded file id or URL); repeatable. Replaces the node's assets.",
    ),
    search_text: str | None = typer.Option(
        None,
        "--search-text",
        help="New extra search text.",
    ),
    edge_id: str | None = typer.Option(
        None,
        "--edge-id",
        help="entity_id of a binary edge to update instead of a node (from hm relationships / hm nodes);"
        " a hyperedge cannot be updated: forget it and create it again.",
    ),
    edge_version: int | None = typer.Option(
        None,
        "--edge-version",
        min=0,
        help="Expected edge write_version (optimistic concurrency); needs --edge-id.",
    ),
):
    """Update an existing node — or one edge with --edge-id.

    Only the fields you provide are changed; omitted fields stay the same.
    To change an edge's endpoints or type, forget it and create it again.
    """
    _target(key, edge_id, edge_version)
    parsed_data = parse_json_option(data, "--data", expect=dict)
    _out(
        _client().update(
            key,
            description=description,
            node_type=node_type,
            data=parsed_data,
            assets=assets or None,
            search_text=search_text,
            edge_id=edge_id,
            edge_version=edge_version,
        )
    )


@app.command(
    epilog="""[bold]Examples[/bold]
  hm forget decision_old_auth
  hm forget --edge-id EDGE_ENTITY_ID
  hm forget --edge-id EDGE_ENTITY_ID --edge-version 2""",
)
def forget(
    key: str | None = typer.Argument(
        None,
        help="Key of the node to delete (omit when using --edge-id).",
        show_default=False,
    ),
    edge_id: str | None = typer.Option(
        None,
        "--edge-id",
        help="entity_id of a single binary edge or hyperedge to delete instead of a node.",
    ),
    edge_version: int | None = typer.Option(
        None,
        "--edge-version",
        min=0,
        help="Expected edge write_version (optimistic concurrency); needs --edge-id.",
    ),
):
    """Delete a node and all its edges — or a single edge with --edge-id.

    Node deletion may complete asynchronously: the server then answers
    202 with status "deleting" and the node is hidden immediately.
    """
    _target(key, edge_id, edge_version)
    _out(_client().forget(key, edge_id=edge_id, edge_version=edge_version))


@app.command(
    epilog="""[bold]Relationship Labels[/bold]
  Describe how nodes connect in plain language. Be specific about WHY.

  BAD:   --rel depends_on
  GOOD:  --rel "API depends on Redis for session caching and rate limiting"

[bold]Examples[/bold]
  hm relate --from person_alice --to decision_jwt --rel "Alice drove the JWT decision based on her scaling experience"
  hm relate --rels '[{"from_key":"a","to_key":"b","relationship":"a feeds b"},
                     {"participant_keys":["a","b","c"],"relationship":"joint_review_board",
                      "description":"All three must sign off on schema changes; removing one changes approval"}]'""",
)
def relate(
    from_key: str | None = typer.Option(
        None,
        "--from",
        help="Source node key.",
    ),
    to_key: str | None = typer.Option(
        None,
        "--to",
        help="Target node key.",
    ),
    rel: str | None = typer.Option(
        None,
        "--rel",
        help="Relationship label — describe WHY the connection exists.",
    ),
    relationships: str | None = typer.Option(
        None,
        "--rels",
        help="JSON array of relationship objects (binary edges and hyperedges; or @file.json).",
    ),
):
    """Create relationships: one binary edge, or a batch with --rels.

    Relationships are the edges of the memory graph. A binary edge connects
    a source node to a target node with a label explaining why the
    connection exists. --rels accepts several edges at once, including
    hyperedges ({"participant_keys": [...], "relationship", "description"}).
    """
    single = (from_key, to_key, rel)
    if relationships is not None:
        if any(v is not None for v in single):
            raise typer.BadParameter("use either --rels or --from/--to/--rel", param_hint="--rels")
        payload = parse_json_option(relationships, "--rels", expect=list)
    else:
        if any(v is None for v in single):
            raise typer.BadParameter("--from, --to and --rel are all required", param_hint="--from/--to/--rel")
        payload = [{"from_key": from_key, "to_key": to_key, "relationship": rel}]
    _out(_client().add_relationships(payload))
