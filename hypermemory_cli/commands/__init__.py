"""HyperMemory CLI commands package — assembles the Typer app."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from typing import Any

import typer
from rich.console import Console
from typer.core import TyperGroup

from .. import __version__ as __version__
from .. import output
from .._click import Abort, ClickException
from ..client import HyperMemoryClient
from ..config import DEFAULT_API_URL as DEFAULT_API_URL
from ..errors import ExitCode, HyperMemoryError
from . import guide

err = Console(stderr=True)

_JSON_FLAG = "--json"


class HMGroup(TyperGroup):
    """The root command group.

    - Accepts ``--json`` anywhere before ``--`` (``hm --json recall q`` and
      ``hm recall q --json`` are the same).
    - Renders :class:`HyperMemoryError` in the active output mode and exits
      with its stable exit code.
    - In JSON mode, reports usage errors as JSON on stderr.
    - Shows the commands in the order of :mod:`.guide`.
    """

    def list_commands(self, ctx: Any) -> list[str]:
        known = super().list_commands(ctx)
        return [n for n in guide.ORDER if n in known] + [n for n in known if n not in guide.ORDER]

    def format_help(self, ctx: Any, formatter: Any) -> None:
        super().format_help(ctx, formatter)
        guide.print_epilog(guide.EPILOG)

    def parse_args(self, ctx: Any, args: list[str]) -> list[str]:
        output.set_json_mode(False)
        kept: list[str] = []
        passthrough = False
        for arg in args:
            if passthrough:
                kept.append(arg)
            elif arg == "--":
                passthrough = True
                kept.append(arg)
            elif arg == _JSON_FLAG:
                output.set_json_mode(True)
            else:
                kept.append(arg)
        return super().parse_args(ctx, kept)

    def main(  # type: ignore[override]
        self,
        args: Any = None,
        prog_name: str | None = None,
        complete_var: str | None = None,
        standalone_mode: bool = True,
        **extra: Any,
    ) -> Any:
        try:
            rv = super().main(
                args=args,
                prog_name=prog_name,
                complete_var=complete_var,
                standalone_mode=False,
                **extra,
            )
        except HyperMemoryError as error:
            output.emit_error(error)
            if not standalone_mode:
                raise
            sys.exit(int(error.exit_code))
        except ClickException as error:
            if not standalone_mode:
                raise
            if output.json_mode():
                output.emit_usage_error(error.format_message(), error.exit_code)
            else:
                from typer import rich_utils

                rich_utils.rich_format_error(error)
            sys.exit(error.exit_code)
        except Abort:
            if not standalone_mode:
                raise
            typer.echo("Aborted!", err=True)
            sys.exit(1)
        if not standalone_mode:
            return rv
        sys.exit(rv if isinstance(rv, int) else 0)


_ABOUT = "HyperMemory gives your AI agents a memory that lasts. hm sets it up and works with it."

app = typer.Typer(
    name="hm",
    cls=HMGroup,
    help=_ABOUT,
    context_settings={"help_option_names": ["--help", "-h"]},
    no_args_is_help=True,
    add_completion=False,
    rich_markup_mode="rich",
)


@app.callback()
def _root(
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Machine output: raw server JSON on stdout, JSON errors on stderr. Also accepted after the command.",
    ),
    version: bool = typer.Option(
        False, "--version", "-V", help="Print the version and exit.", callback=guide.show_version, is_eager=True
    ),
) -> None:
    if json_output:
        output.set_json_mode(True)


def _out(data: Any, human: Callable[[Any], None] | None = None) -> None:
    """Emit a result; `human` renders it on an interactive terminal instead of JSON."""
    if human is not None and not output.json_mode() and sys.stdout.isatty():
        human(data)
        return
    output.emit(data)


def _client() -> HyperMemoryClient:
    from .. import main as main_module

    return main_module.HyperMemoryClient(main_module.load_config())


READ_ORG_HELP = (
    "Read this organization's graph instead of your own: one of your organization ids (`hm org list`), "
    "or 'none' for your own graph. Default: your own graph."
)


def read_target(org: str | None) -> str | None:
    """The organization_id a read sends: --org when given, else None (your own graph)."""
    if org is None:
        return None
    if not org.strip():
        raise typer.BadParameter("must be an organization id or 'none'", param_hint="--org")
    return org.strip()


def parse_json_option(value: str | None, option: str, *, expect: type | None = None) -> Any:
    """Parse a JSON-valued option (``@path`` reads a file); bad input is a usage error."""
    if value is None:
        return None
    try:
        if value.startswith("@"):
            with open(value[1:], encoding="utf-8") as handle:
                parsed = json.load(handle)
        else:
            parsed = json.loads(value)
    except OSError as exc:
        raise typer.BadParameter(f"cannot read {value[1:]}: {exc.strerror}", param_hint=option) from exc
    except json.JSONDecodeError as exc:
        raise typer.BadParameter(
            f"invalid JSON: {exc.msg} (line {exc.lineno} col {exc.colno})", param_hint=option
        ) from exc
    if expect is not None and not isinstance(parsed, expect):
        kind = {dict: "a JSON object", list: "a JSON array"}.get(expect, expect.__name__)
        raise typer.BadParameter(f"must be {kind}", param_hint=option)
    return parsed


__all__ = [
    "DEFAULT_API_URL",
    "ExitCode",
    "HyperMemoryError",
    "_client",
    "_out",
    "app",
    "err",
    "parse_json_option",
]

# Register command modules (must come after app definition)
from . import admin as admin
from . import auth as auth
from . import cloud as cloud
from . import org as org
from . import recall as recall
from . import setup as setup
from . import skill as skill
from . import store as store
from . import tabular as tabular
from . import timeline as timeline
from . import tokens as tokens
from . import upload as upload
from . import weekly_summary as weekly_summary

app.command(name="help")(guide.help_command)
app.command()(guide.man)


def _arrange(typer_app: typer.Typer, panels: dict[str, str] | None) -> None:
    """Give every command its group on the help page, and a help page that keeps the lines of its examples.

    A command that people can see but that no group names is a mistake: KeyError.
    """
    for info in typer_app.registered_commands:
        info.cls = guide.HMCommand
        name = info.name or getattr(info.callback, "__name__", "").replace("_", "-")
        if panels is not None and not info.hidden:
            info.rich_help_panel = panels[name]
    for group in typer_app.registered_groups:
        sub = group.typer_instance
        if sub is not None:
            if panels is not None and group.hidden is not True:
                group.rich_help_panel = panels[str(sub.info.name)]
            _arrange(sub, None)


_arrange(app, guide.PANEL)
