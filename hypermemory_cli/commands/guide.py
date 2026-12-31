"""How people find their way: the groups on the help page, `hm help`, `hm man` and the text below each help page."""

from __future__ import annotations

import io
import sys
from typing import Annotated, Any

import typer
from rich.console import Console
from typer.core import TyperCommand

from .. import __version__

DOCS = "https://docs.hypermemory.io/connect/cli"

# Every command a person can run, in the order the help page shows them.
GROUPS: dict[str, tuple[str, ...]] = {
    "Set up": ("setup", "cloud", "install", "doctor", "login", "logout", "org", "config", "uninstall"),
    "Look at your memory": ("recall", "nodes", "find", "relationships", "overview", "timeline", "orphans"),
    "Change your memory": ("store", "update", "relate", "forget", "ingest", "timeline-write"),
    "Files and backup": ("upload", "files", "tabular", "export"),
    "Help and service": ("help", "man", "version", "skill", "hm_tokens", "health", "ready"),
}
ORDER = [name for names in GROUPS.values() for name in names]
PANEL = {name: title for title, names in GROUPS.items() for name in names}

EPILOG = f"""[bold]Start here[/bold]
  hm setup all               set up HyperMemory in every agent on this computer
  hm cloud setup             use HyperMemory in Claude's cloud sessions too
  hm doctor                  check that everything works
  hm install --update        get the latest version
  hm uninstall               remove everything; your memories stay in your account

  After the setup your agents search and save by themselves. You can do it too:
  hm recall "what did we decide about pricing?"
  hm store fact_office "The office is in Lisbon" --type fact

[bold]More help[/bold]
  hm help COMMAND            how one command works, with examples
  hm man                     the whole manual
  {DOCS}"""

TOPICS = """[bold]Signing in[/bold]
  hm login                     in your browser (recommended)
  hm login --no-browser        sign in on another device and paste the address back
  hm login --api-key hm_...    with an API key, checked before it is saved
  HYPERMEMORY_API_KEY          an environment variable with an API key
  Your sign-in is kept in the system's keyring when there is one, otherwise in
  ~/.config/hypermemory/config.json, which only you can read.

[bold]Output[/bold]
  Commands that read or change memory print JSON; errors go to stderr.
  With --json, anywhere on the line, the answer is one line of JSON and an
  error is one JSON object.

[bold]Exit codes[/bold]
  0 ok, 1 other, 2 wrong usage, 3 not signed in, 4 not allowed, 5 not found,
  6 rejected, 7 too many requests, 8 server, 9 network, 10 incomplete"""


def print_epilog(text: str) -> None:
    """The text below a help page, line by line as it is written.

    Typer's own drawing of it joins lines or spreads them out, depending on Typer's version.
    """
    Console(highlight=False).print(f"\n{text.strip()}\n", soft_wrap=True)


class HMCommand(TyperCommand):
    """A command whose help page ends with its epilog exactly as written."""

    def format_help(self, ctx: Any, formatter: Any) -> None:
        epilog, self.epilog = self.epilog, None
        try:
            super().format_help(ctx, formatter)
        finally:
            self.epilog = epilog
        if epilog:
            print_epilog(epilog)


def _find(ctx: typer.Context, words: list[str]) -> tuple[Any, Any]:
    """The command that these words name, with the context its help page needs."""
    current = ctx.find_root()
    command: Any = current.command
    for word in words:
        # resolve_command raises the same error, with the same suggestions, as typing the wrong command does.
        if not hasattr(command, "resolve_command"):
            raise typer.BadParameter(f"`{current.command_path}` has no commands of its own", param_hint="COMMAND")
        _, command, _ = command.resolve_command(current, [word])
        current = type(current)(command, parent=current, info_name=word)
    return command, current


def _show(command: Any, context: Any) -> None:
    """Print one help page."""
    text = command.get_help(context)
    if text:  # empty when Typer already printed it
        typer.echo(text)


def _pages(command: Any, context: Any) -> None:
    """The help page of this command and of every command below it."""
    _show(command, context)
    if not hasattr(command, "list_commands"):
        return
    for name in command.list_commands(context):
        child = command.get_command(context, name)
        if not child.hidden:
            _pages(child, type(context)(child, parent=context, info_name=name))


def help_command(
    ctx: typer.Context,
    command: Annotated[
        list[str] | None, typer.Argument(help="The command to explain.", metavar="[COMMAND]", show_default=False)
    ] = None,
) -> None:
    """Explain hm, or one command."""
    _show(*_find(ctx, command or []))


def _is_terminal(stream: Any) -> bool:
    return stream.isatty()


def man(
    ctx: typer.Context,
    command: Annotated[
        list[str] | None, typer.Argument(help="Only this command.", metavar="[COMMAND]", show_default=False)
    ] = None,
) -> None:
    """Show the whole manual: every command with its options and examples."""
    words = command or []
    target = _find(ctx, words)
    real, page = sys.stdout, io.StringIO()
    sys.stdout = page  # the help pages print themselves
    try:
        _pages(*target)
        if not words:
            print_epilog(TOPICS)
    finally:
        sys.stdout = real
    if _is_terminal(real):
        import pydoc

        pydoc.pager(page.getvalue())  # q leaves it, / searches
    else:
        typer.echo(page.getvalue())


def show_version(value: bool) -> None:
    """`hm --version`, the way other commands have it."""
    if value:
        typer.echo(f"hm {__version__}")
        raise typer.Exit
