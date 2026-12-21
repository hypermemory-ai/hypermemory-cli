"""Organization memory commands: bind this project to one of your organizations, or to none."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from .. import org_memory, projects
from ..errors import ExitCode, HyperMemoryError
from . import _client, _out, app

org_app = typer.Typer(
    name="org",
    help=(
        "Choose whose shared memory a project uses.\n\nWith one organization, its memory is always included in "
        "recall; with several, bind each project to one (or to none)."
    ),
    no_args_is_help=True,
    rich_markup_mode="rich",
    epilog="""[bold]Examples[/bold]
  hm org list
  hm org use ORGANIZATION_ID
  hm org use none
  hm org show
  hm org clear""",
)
app.add_typer(org_app)


def _organizations() -> list[org_memory.Organization]:
    try:
        return org_memory.overview_organizations(_client().overview())
    except org_memory.OrgMemoryError as exc:
        raise HyperMemoryError(
            f"the server's overview answer has malformed organizations: {exc}",
            exit_code=ExitCode.ERROR,
            code="malformed_response",
        ) from exc


def _binding_json(binding: projects.Binding | None) -> dict[str, str] | None:
    return binding.as_json() if binding is not None else None


def _binding_text(root: Path, binding: projects.Binding | None) -> str:
    if binding is None:
        return f"{root} has no organization binding."
    if binding.excluded:
        return f"{root} is bound to none: recall includes personal memory only."
    return f"{root} is bound to {binding.name} ({binding.organization_id})."


def _render_list(data: dict[str, Any]) -> None:
    console = Console()
    organizations = data["organizations"]
    if not organizations:
        console.print("You do not belong to any organization; recall includes personal memory only.")
        return
    table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
    table.add_column("")
    table.add_column("organization_id")
    table.add_column("name")
    for org in organizations:
        table.add_row("*" if org["bound"] else "", escape(org["organization_id"]), escape(org["name"]))
    console.print(table)
    binding = data["binding"]
    if binding is None:
        console.print(f"\n{escape(data['project'])} is not bound; choose with `hm org use ORGANIZATION_ID|none`.")
    elif binding["organization_id"] == projects.NO_ORGANIZATION:
        console.print(f"\n{escape(data['project'])} is bound to none (personal memory only).")


@org_app.command("list")
def list_organizations() -> None:
    """List your organizations; * marks the one this project is bound to.

    Prints {project, binding, organizations[{organization_id, name, bound}]}.
    binding is null when this project has none.
    """
    root = projects.project_root()
    binding = projects.binding_for(root)
    organizations = _organizations()
    bound_id = binding.organization_id if binding is not None else None
    _out(
        {
            "project": str(root),
            "binding": _binding_json(binding),
            "organizations": [{**org.as_json(), "bound": org.organization_id == bound_id} for org in organizations],
        },
        human=_render_list,
    )


@org_app.command("use")
def use(
    organization_id: Annotated[
        str,
        typer.Argument(
            help="One of your organization ids (`hm org list`), or 'none' for personal memory only.",
            show_default=False,
        ),
    ],
) -> None:
    """Bind this project to an organization (or to none) for every recall made in it.

    The project is the enclosing git repository (its main working tree, shared by its
    worktrees), else the current directory.
    The binding is stored per user in ~/.config/hypermemory/projects.json.
    """
    organization_id = organization_id.strip()
    if not organization_id:
        raise typer.BadParameter("must be an organization id or 'none'", param_hint="ORGANIZATION_ID")
    root = projects.project_root()
    if organization_id == projects.NO_ORGANIZATION:
        binding = projects.Binding(organization_id=projects.NO_ORGANIZATION, name="")
    else:
        organizations = _organizations()
        match = next((org for org in organizations if org.organization_id == organization_id), None)
        if match is None:
            if organizations:
                hint = f"({org_memory.choices(organizations)}); use one of those ids, or 'none'"
            else:
                hint = "(you belong to no organization); only 'none' applies"
            raise HyperMemoryError(
                f"{organization_id!r} is not one of your organizations {hint}",
                exit_code=ExitCode.REJECTED,
                code="unknown_organization",
            )
        binding = projects.Binding(organization_id=match.organization_id, name=match.name)
    projects.bind(root, binding)
    _out(
        {"project": str(root), "binding": binding.as_json()},
        human=lambda _data: Console().print(escape(_binding_text(root, binding))),
    )


@org_app.command("show")
def show() -> None:
    """Show this project's organization binding.

    Prints {project, binding}; binding is null when this project has none.
    """
    root = projects.project_root()
    binding = projects.binding_for(root)
    _out(
        {"project": str(root), "binding": _binding_json(binding)},
        human=lambda _data: Console().print(escape(_binding_text(root, binding))),
    )


@org_app.command("clear")
def clear() -> None:
    """Remove this project's organization binding.

    Prints {project, cleared}; cleared is false when the project had none.
    """
    root = projects.project_root()
    cleared = projects.clear(root)
    message = f"Removed the organization binding of {root}." if cleared else f"{root} had no organization binding."
    _out({"project": str(root), "cleared": cleared}, human=lambda _data: Console().print(escape(message)))
