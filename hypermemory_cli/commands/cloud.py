"""`hm cloud setup`: HyperMemory in the cloud sessions of the person's Claude account."""

from __future__ import annotations

import os
import sys
from typing import Annotated

import typer
from rich.markup import escape

from .. import auth, output
from ..setup import cloud
from ..setup.paths import SetupError
from . import _out, app, err

cloud_app = typer.Typer(
    name="cloud",
    help="Use HyperMemory in Claude's cloud sessions.",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
app.add_typer(cloud_app)


def _person_is_here() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _open_session() -> bool:
    """Open the filled-in cloud session; False when this computer has no browser."""
    link = cloud.session_link()
    if auth.browser_unavailable(dict(os.environ)) is not None or not auth._open_browser(link):
        return False
    cloud.remember(cloud.OPENED)
    typer.echo("Claude's cloud sessions: press Send on the page that just opened, then approve Claude's card.")
    return True


def _during_install() -> None:
    """Once, for a person whose Claude has HyperMemory here. Asks nothing, and waits for nothing."""
    if cloud.claude_is_set_up() and _person_is_here() and cloud.status() is None:
        _open_session()


@cloud_app.command(
    epilog="""[bold]What it does[/bold]
  Claude's cloud sessions run on a machine of their own, without the files
  hm setup wrote here. This opens a new cloud session with a request filled
  in. Press Send: Claude proposes a few lines for the setup script of your
  cloud environment, and you approve them on a card. Claude also says so
  when the HyperMemory connector is still missing from your account.

  From then on every new cloud session installs the hooks, which let Claude
  use other tools only after it searched your memory, and end its turn only
  after it saved. If that ever fails, Claude tells you. No key is needed.

[bold]Undo[/bold]
  Delete the lines from the environment's Setup script. Or keep them, and
  switch the hooks off with an environment variable there:
    HYPERMEMORY_HOOKS=off
  Disconnect HyperMemory at https://claude.ai/customize/connectors to end
  Claude's access to your memory. New sessions follow either change.

[bold]Examples[/bold]
  hm cloud setup
  hm cloud setup --print > setup.sh   # a script to paste, without a download""",
)
def setup(
    print_only: Annotated[
        bool, typer.Option("--print", help="Only print a setup script that downloads nothing, to paste yourself.")
    ] = False,
    during_install: Annotated[
        bool, typer.Option("--offer", hidden=True, help="Only when it was never done (used by install.sh).")
    ] = False,
) -> None:
    """Set up HyperMemory for Claude's cloud sessions: opens a session that does it."""
    try:
        if print_only:
            typer.echo(cloud.script(), nl=False)
        elif during_install:
            _during_install()
        elif output.json_mode() or not _person_is_here():
            # Nobody at a terminal: what to open and enter, as data.
            _out(
                {
                    "session_link": cloud.session_link(),
                    "request": cloud.request(),
                    "setup_lines": cloud.setup_lines(),
                    "connector": {"name": cloud.CONNECTOR_NAME, "url": cloud.connector_url()},
                    "connectors_page": cloud.CONNECTORS_PAGE,
                }
            )
        elif not _open_session():
            typer.echo(f"No browser opens here. Start a session at {cloud.SESSION_PAGE} and send this:\n")
            typer.echo(cloud.request())
    except (SetupError, OSError) as exc:
        err.print(f"[red]Error:[/red] {escape(str(exc))}", highlight=False)
        raise typer.Exit(1) from None
