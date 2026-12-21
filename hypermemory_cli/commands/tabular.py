"""`hm tabular`: query uploaded spreadsheets and CSV files (hm_tabular).

Each subcommand calls its own route, POST /api/v1/memory/tabular/{mode},
with the hm_tabular arguments for that mode. FILE_ID is the file_id that
`hm upload` / `hm files` report.
"""

from __future__ import annotations

from typing import Annotated

import typer

from . import _client, _out, app

tabular_app = typer.Typer(
    name="tabular",
    help="Query uploaded spreadsheets and CSV files: outline, range, search, trace.",
    no_args_is_help=True,
    rich_markup_mode="rich",
    epilog="""[bold]Examples[/bold]
  hm tabular outline FILE_ID
  hm tabular range FILE_ID --sheet Sheet1 --range A1:D20
  hm tabular search FILE_ID "revenue" --limit 10
  hm tabular trace FILE_ID --sheet Model --cell F12 --direction dependents""",
)
app.add_typer(tabular_app)

FileId = Annotated[str, typer.Argument(help="file_id of an uploaded spreadsheet or CSV (see `hm files`).")]


@tabular_app.command("outline")
def outline(
    file_id: FileId,
    include_regions: Annotated[
        bool | None,
        typer.Option(
            "--regions/--no-regions",
            help="Include detected table regions per sheet (server default: yes).",
            show_default=False,
        ),
    ] = None,
    max_sheets: Annotated[
        int | None,
        typer.Option("--max-sheets", min=1, max=500, help="Maximum sheets to describe, 1-500 (server default 250)."),
    ] = None,
) -> None:
    """Workbook → sheet → region hierarchy of a file."""
    _out(_client().tabular("outline", file_id, include_regions=include_regions, max_sheets=max_sheets))


@tabular_app.command("range")
def range_(
    file_id: FileId,
    sheet: Annotated[str, typer.Option("--sheet", "-s", help="Sheet id or name.")],
    cell_range: Annotated[str, typer.Option("--range", "-r", help="A1 range, e.g. A1:D20.")],
    max_cells: Annotated[
        int | None,
        typer.Option("--max-cells", min=1, max=2000, help="Cell budget, 1-2000 (server default 2000)."),
    ] = None,
) -> None:
    """Hydrate the cells of an exact A1 range."""
    _out(_client().tabular("range", file_id, sheet=sheet, range=cell_range, max_cells=max_cells))


@tabular_app.command("search")
def search(
    file_id: FileId,
    query: Annotated[str, typer.Argument(help="Text to find in regions, headers, labels, values and formats.")],
    sheet: Annotated[str | None, typer.Option("--sheet", "-s", help="Restrict the search to one sheet.")] = None,
    limit: Annotated[
        int | None, typer.Option("--limit", "-l", min=1, max=50, help="Maximum hits, 1-50 (server default 25).")
    ] = None,
) -> None:
    """Search a file's regions, headers, labels, values and formats."""
    if not query.strip():
        raise typer.BadParameter("must not be empty", param_hint="QUERY")
    _out(_client().tabular("search", file_id, query=query, sheet=sheet, limit=limit))


@tabular_app.command("trace")
def trace(
    file_id: FileId,
    sheet: Annotated[str, typer.Option("--sheet", "-s", help="Sheet id or name of the cell.")],
    cell: Annotated[str, typer.Option("--cell", "-c", help="A1 cell to trace, e.g. F12.")],
    direction: Annotated[
        str | None,
        typer.Option("--direction", "-d", help="precedents (server default) or dependents."),
    ] = None,
    max_depth: Annotated[
        int | None, typer.Option("--max-depth", min=1, max=8, help="Lineage depth, 1-8 (server default 6).")
    ] = None,
    max_nodes: Annotated[
        int | None, typer.Option("--max-nodes", min=1, max=500, help="Maximum nodes, 1-500 (server default 200).")
    ] = None,
) -> None:
    """Formula lineage (precedents or dependents) of one cell."""
    if direction is not None and direction not in ("precedents", "dependents"):
        raise typer.BadParameter("must be 'precedents' or 'dependents'", param_hint="--direction")
    _out(
        _client().tabular(
            "trace",
            file_id,
            sheet=sheet,
            cell=cell,
            direction=direction,
            max_depth=max_depth,
            max_nodes=max_nodes,
        )
    )
