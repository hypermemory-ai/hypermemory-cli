"""Operations commands: health, ready, export, version."""

from __future__ import annotations

import contextlib
import hashlib
import os
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.table import Table

from .. import __version__, output
from ..client import HyperMemoryClient
from ..errors import ExitCode, HyperMemoryError
from . import _client, _out, app

_PENDING = ("queued", "running")


def _render_health(data: Any) -> None:
    console = Console()
    status = data.get("status") if isinstance(data, dict) else None
    colour = "green" if status == "ok" else "yellow"
    console.print(f"[bold]status[/bold]  [{colour}]{status}[/{colour}]")
    checks = data.get("checks") if isinstance(data, dict) else None
    if isinstance(checks, dict) and checks:
        table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
        table.add_column("check")
        table.add_column("state")
        for name, state in checks.items():
            good = state in ("ok", "enabled")
            table.add_row(name, f"[{'green' if good else 'yellow'}]{state}[/]")
        console.print(table)


@app.command(
    epilog="""[bold]Examples[/bold]
  hm health
  hm --json health | jq -r '.status'""",
)
def health():
    """Check server health with your credentials.

    Returns {status: ok|degraded, checks: {runtime, oauth_state,
    graph_writes}}. "degraded" means the server answered but a dependency
    is unavailable or graph writes are disabled.
    """
    _out(_client().health(), human=_render_health)


@app.command()
def ready():
    """Check that the server is ready to serve requests.

    Prints {"status": "ready"}; a server that is not ready answers 503 and
    the command exits 8.
    """
    _out(_client().ready())


@contextlib.contextmanager
def _progress(message: str) -> Iterator[Any]:
    """A spinner on an interactive stderr in human mode; a no-op otherwise."""
    if output.json_mode() or not sys.stderr.isatty():
        yield None
        return
    with Console(stderr=True).status(message) as status:
        yield status


def _wait_for_export(client: HyperMemoryClient, export_id: str, timeout: float, interval: float) -> dict:
    """Poll the export status resource until it is published; raise otherwise."""
    deadline = time.monotonic() + timeout
    with _progress(f"Export {export_id}: queued") as spinner:
        while True:
            status = client.export_status(export_id)
            state = status.get("status") if isinstance(status, dict) else None
            if state == "published":
                return status
            if state in ("failed", "expired"):
                reason = status.get("error_code")
                raise HyperMemoryError(
                    f"export {export_id} {state}" + (f": {reason}" if reason else ""),
                    exit_code=ExitCode.INCOMPLETE,
                    code=f"export_{state}",
                    body=status,
                )
            if state not in _PENDING:
                raise HyperMemoryError(
                    f"export {export_id} has an unexpected status {state!r}", code="invalid_response", body=status
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise HyperMemoryError(
                    f"export {export_id} is still {state} after {timeout:g}s; "
                    f"resume with `hm export --export-id {export_id}`",
                    exit_code=ExitCode.INCOMPLETE,
                    code="export_timeout",
                    retryable=True,
                    body=status,
                )
            if spinner is not None:
                spinner.update(f"Export {export_id}: {state}")
            time.sleep(min(interval, remaining))


def _verify(status: dict, size: int, digest: str) -> None:
    expected_bytes = status.get("bytes")
    expected_sha = status.get("sha256")
    if isinstance(expected_bytes, int) and expected_bytes != size:
        raise HyperMemoryError(
            f"export download is {size} bytes, the export reports {expected_bytes}", code="integrity_error"
        )
    if isinstance(expected_sha, str) and expected_sha and expected_sha.lower() != digest:
        raise HyperMemoryError("export download does not match the export's sha256", code="integrity_error")


def _download(client: HyperMemoryClient, status: dict, output_file: Path | None) -> dict:
    download_url = status.get("download_url")
    if not isinstance(download_url, str) or not download_url:
        raise HyperMemoryError("published export has no download_url", code="invalid_response", body=status)
    hasher = hashlib.sha256()
    size = 0
    url = client.export_download_url(download_url)
    if output_file is None:
        sink = typer.get_binary_stream("stdout")
        with client.stream_get(url) as resp:
            for chunk in resp.iter_bytes():
                hasher.update(chunk)
                size += len(chunk)
                sink.write(chunk)
        sink.flush()
        _verify(status, size, hasher.hexdigest())
        return {"bytes": size}
    tmp = output_file.with_name(f".{output_file.name}.part")
    try:
        with client.stream_get(url) as resp, open(tmp, "wb") as sink:
            for chunk in resp.iter_bytes():
                hasher.update(chunk)
                size += len(chunk)
                sink.write(chunk)
        _verify(status, size, hasher.hexdigest())
        os.replace(tmp, output_file)
    finally:
        if tmp.exists():
            tmp.unlink()
    return {"bytes": size}


@app.command(
    epilog="""[bold]How It Works[/bold]
  The server builds the export in the background: the CLI creates it
  (POST /api/v1/memory/exports), polls its status until it is published,
  then downloads the document with its short-lived token and checks its
  size and sha256.

[bold]Examples[/bold]
  hm export -o memory-backup.json
  hm export | jq '.nodes | length'
  hm export --no-wait                     # prints {export_id, status, status_url}
  hm export --export-id EXPORT_ID -o backup.json   # resume a started export""",
)
def export(
    output_file: Path | None = typer.Option(
        None,
        "--output",
        "-o",
        help="Write the export to this file (default: stdout).",
        dir_okay=False,
        writable=True,
    ),
    wait: bool = typer.Option(
        True,
        "--wait/--no-wait",
        help="Wait for the export and download it; --no-wait prints the export status and exits.",
    ),
    export_id: str | None = typer.Option(
        None,
        "--export-id",
        help="Resume an export created earlier (e.g. with --no-wait) instead of starting one.",
    ),
    timeout: float = typer.Option(600.0, "--timeout", min=1.0, help="Seconds to wait for the export (default 600)."),
    interval: float = typer.Option(2.0, "--interval", min=0.0, help="Seconds between status polls (default 2)."),
):
    """Export the entire memory graph as a JSON document.

    Without --output the document is written to stdout as-is. With
    --output, stdout gets a summary (the export status plus the file path
    and size). A failed or expired export, or one still running at
    --timeout, exits 10.
    """
    client = _client()
    try:
        if export_id is None:
            created = client.export_create()
            export_id = created.get("export_id") if isinstance(created, dict) else None
            if not isinstance(export_id, str) or not export_id:
                raise HyperMemoryError("export creation returned no export_id", code="invalid_response", body=created)
            if not wait:
                _out(created)
                return
        elif not wait:
            _out(client.export_status(export_id))
            return
        status = _wait_for_export(client, export_id, timeout, interval)
        written = _download(client, status, output_file)
        if output_file is not None:
            summary = {k: v for k, v in status.items() if k != "download_url"}
            summary["output"] = str(output_file)
            summary["written_bytes"] = written["bytes"]
            _out(summary)
            output.info(f"[green]Exported[/green] {written['bytes']} bytes to {output_file}")
    finally:
        client.close()


@app.command()
def version():
    """Print the CLI version."""
    if output.json_mode():
        output.emit({"version": __version__})
        return
    print(f"hm {__version__}")
