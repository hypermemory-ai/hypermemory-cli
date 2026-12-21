"""The Click exception classes Typer raises.

Typer up to 0.25 depends on the `click` distribution; later releases vendor
it as ``typer._click`` (and define ``Abort`` themselves) and no longer
install `click`. Parsing errors come from whichever copy Typer uses, so the
CLI must catch that copy's classes — never a separately installed `click`.
Both are reachable through Typer's public names in every version.
"""

from __future__ import annotations

import typer

ClickException: type[Exception] = next(cls for cls in typer.BadParameter.__mro__ if cls.__name__ == "ClickException")
Abort: type[BaseException] = typer.Abort

__all__ = ["Abort", "ClickException"]
