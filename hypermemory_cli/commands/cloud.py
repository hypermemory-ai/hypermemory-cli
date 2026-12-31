"""`hm cloud setup`: HyperMemory in the cloud sessions of the person's Claude account."""

from __future__ import annotations

import os
import sys
from typing import Annotated

import typer
from rich.markup import escape

from .. import auth, output
from .._click import Abort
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


def _can_ask() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _wait(text: str) -> None:
    """Wait for Enter."""
    typer.prompt(f"  {text}", default="", show_default=False, prompt_suffix=" ")


def _open(url: str) -> None:
    """Open a page, or name it when this computer cannot."""
    opened = auth.browser_unavailable(dict(os.environ)) is None and auth._open_browser(url)
    typer.echo(f"  {'Opened' if opened else 'Open this page in your browser:'} {url}")


def _connector() -> None:
    url = cloud.connector_url()
    typer.echo("\nStep 1 of 2: connect HyperMemory to your Claude account")
    typer.echo("  Is HyperMemory already among your connectors there, and connected? Then go on to step 2.")
    _wait("Press Enter to open your Claude connectors.")
    copied = cloud.copy(url)
    _open(cloud.CONNECTORS_PAGE)
    typer.echo(f"""
  1. Select Add, then Add custom connector.
  2. Enter this address{" (it is on your clipboard)" if copied else ""} and click Continue:
       {url}
  3. Name it {cloud.CONNECTOR_NAME}. Leave the sign-in as Claude detected it (OAuth). Click Add.
  4. Click Connect and sign in to HyperMemory.

  On a Team or Enterprise plan an owner adds the connector first; then you click Connect.
""")
    _wait("Press Enter when it is connected.")


def _script() -> None:
    copied = cloud.copy(cloud.script())
    typer.echo("\nStep 2 of 2: give your cloud sessions the setup script")
    if copied:
        typer.echo("  The script is on your clipboard. It holds no key.")
    else:
        typer.echo("  Copy the script that this command prints: hm cloud setup --print. It holds no key.")
    _wait("Press Enter to open Claude Code on the web.")
    _open(cloud.ENVIRONMENTS_PAGE)
    typer.echo("""
  1. Below the message box, click the environment's name (Default, if you never made one).
  2. Point at that environment in the list and click its settings icon.
  3. Paste the script into Setup script. If a script is there already, paste below it.
     If you pasted an older HyperMemory script before, replace that part.
  4. Click Save changes.
""")
    _wait("Press Enter when you saved it.")


def _walk_through() -> None:
    typer.echo("HyperMemory in Claude's cloud sessions: two steps in your browser, once. You need no key.")
    typer.echo("Claude does not let a program do this for you. Ctrl+C stops at any time.")
    _connector()
    _script()
    cloud.remember(cloud.DONE)
    typer.echo("\nDone. New cloud sessions in that environment start with HyperMemory; running ones do not change.")
    typer.echo("To switch it off there, add the environment variable HYPERMEMORY_HOOKS=off, or delete the script.")
    typer.echo('To check, start one and ask: "What do you remember about my projects?"')


def _offer() -> None:
    """Ask once, during an install or update. Never makes the installation fail."""
    status = cloud.status()
    if not cloud.claude_is_set_up() or not _can_ask() or status in (cloud.DONE, cloud.SKIPPED):
        return
    typer.echo("")
    if status == cloud.CHANGED:
        question = "The setup script for Claude's cloud sessions has changed. Put the new one in place now?"
    else:
        typer.echo("HyperMemory works in Claude on this computer. Claude's cloud sessions need their own setup.")
        question = "Set up HyperMemory for Claude's cloud sessions too? It takes two steps in your browser."
    try:
        if typer.confirm(question, default=True):
            _walk_through()
            return
    except (Abort, KeyboardInterrupt):
        typer.echo("")
    cloud.remember(cloud.SKIPPED)
    typer.echo("Skipped. You can do it at any time with `hm cloud setup`.")


@cloud_app.command(
    epilog="""[bold]What it does[/bold]
  Claude's cloud sessions run on a machine of their own, without the files
  hm setup wrote here. Two things in your Claude account bring HyperMemory
  there, and each is done once:
    1. the HyperMemory connector, which you sign in to in your browser
    2. a setup script in your cloud environment. Its hooks let Claude use
       other tools only after it searched your memory, and end its turn
       only after it saved.

  This command opens both pages and copies what you paste. The script holds
  no key. Nothing on this computer changes.

[bold]Undo[/bold]
  Delete the script from the environment's Setup script. Or keep it, and
  switch its hooks off with an environment variable there:
    HYPERMEMORY_HOOKS=off
  Disconnect HyperMemory at https://claude.ai/customize/connectors to end
  Claude's access to your memory. New sessions follow either change.

[bold]Examples[/bold]
  hm cloud setup
  hm cloud setup --print > setup.sh""",
)
def setup(
    print_only: Annotated[
        bool, typer.Option("--print", help="Only print the setup script. Opens and copies nothing.")
    ] = False,
    offer: Annotated[bool, typer.Option("--offer", hidden=True, help="Ask first, once (used by install.sh).")] = False,
) -> None:
    """Set up HyperMemory for Claude's cloud sessions: a connector and a setup script."""
    try:
        if print_only:
            typer.echo(cloud.script(), nl=False)
        elif offer:
            _offer()
        elif output.json_mode() or not _can_ask():
            # Nobody at a terminal: what to enter, as data.
            _out(
                {
                    "connector": {"name": cloud.CONNECTOR_NAME, "url": cloud.connector_url()},
                    "connectors_page": cloud.CONNECTORS_PAGE,
                    "environments_page": cloud.ENVIRONMENTS_PAGE,
                    "setup_script": cloud.script(),
                }
            )
        else:
            _walk_through()
    except (SetupError, OSError) as exc:
        err.print(f"[red]Error:[/red] {escape(str(exc))}", highlight=False)
        raise typer.Exit(1) from None
