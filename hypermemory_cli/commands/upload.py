"""File commands: upload, files (list), orphans."""

from __future__ import annotations

import base64
from pathlib import Path

import typer

from . import READ_ORG_HELP, _client, _out, app, read_target


@app.command(
    epilog="""[bold]Examples[/bold]
  hm upload ./report.pdf
  hm upload ./notes.md --desc "Architecture decision notes"
  hm upload ./diagram.png --key file_arch_diagram""",
)
def upload(
    file: Path = typer.Argument(
        ...,
        help="Path to the file to upload.",
        exists=True,
        readable=True,
        show_default=False,
    ),
    description: str | None = typer.Option(
        None,
        "--desc",
        "-d",
        help="Description for the file node (AI generates one if omitted).",
    ),
    node_key: str | None = typer.Option(
        None,
        "--key",
        "-k",
        help="Graph node key to link to (auto-generated from filename if omitted).",
    ),
):
    """Upload a file to HyperMemory storage.

    The file is stored in S3 and a graph node is created with an
    AI-generated summary. Supported types: PDF, images, text, code,
    audio, video. Requires Pro plan or higher.
    """
    content = file.read_bytes()
    content_b64 = base64.b64encode(content).decode("ascii")
    _out(
        _client().upload_file(
            filename=file.name,
            content_base64=content_b64,
            description=description,
            node_key=node_key,
        )
    )


@app.command(
    epilog="""[bold]Examples[/bold]
  hm files
  hm files --type document
  hm files --search "architecture"
  hm files --limit 10 | jq '.files[].filename'""",
)
def files(
    file_type: str | None = typer.Option(
        None,
        "--type",
        "-t",
        help='Filter by category: "document", "image", "audio", "video".',
    ),
    search: str | None = typer.Option(
        None,
        "--search",
        "-s",
        help="Search in original filename.",
    ),
    limit: int = typer.Option(
        50,
        "--limit",
        "-l",
        help="Maximum results (default 50, max 200).",
    ),
):
    """List files stored in HyperMemory.

    Shows uploaded files with their filename, type, size, associated
    graph node key, and AI-generated summary.
    """
    _out(_client().list_files(file_type=file_type, search=search, limit=limit))


@app.command(
    epilog="""[bold]Examples[/bold]
  hm orphans
  hm orphans --limit 20
  hm orphans --cursor "$(hm orphans | jq -r .next_cursor)" | jq '.orphans[].key'""",
)
def orphans(
    limit: int = typer.Option(
        50,
        "--limit",
        "-l",
        help="Maximum orphans per page (default 50).",
    ),
    cursor: str | None = typer.Option(
        None,
        "--cursor",
        "-c",
        help="next_cursor of the previous page; omit for the first page.",
    ),
    org: str | None = typer.Option(None, "--org", help=READ_ORG_HELP, show_default=False),
):
    """List orphan nodes (nodes with zero edges).

    Orphan nodes have no relates_to edges (in or out) and don't
    participate in any hyperedges. The response includes enrichment
    status to distinguish unenriched nodes (pending worker processing)
    from truly isolated nodes.
    """
    _out(_client().list_orphans(limit=limit, cursor=cursor, organization_id=read_target(org)))
