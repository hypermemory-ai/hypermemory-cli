"""Authentication and configuration commands: login, logout, config."""

from __future__ import annotations

import os
import sys

import typer

from .. import output
from ..auth import LOGIN_TIMEOUT_SECONDS, login_pkce
from ..config import (
    CONFIG_FILE,
    DEFAULT_API_URL,
    Config,
    clear_tokens,
    credential_store,
    load_stored,
    resolve_api_url,
    save_config,
)
from ..errors import ExitCode, HyperMemoryError
from . import _out, app, err


def _read_api_key(given: str | None) -> str:
    """KEY argument, else stdin when piped, else a hidden prompt."""
    if given is not None:
        key = given
    elif not sys.stdin.isatty():
        key = sys.stdin.readline()
    else:
        key = typer.prompt("HyperMemory API key", hide_input=True)
    key = key.strip()
    if not key:
        raise typer.BadParameter("the API key is empty", param_hint="KEY")
    return key


def _validate_api_key(key: str, api_url: str) -> None:
    """Make one authenticated read with the key; raise if the server rejects it."""
    from .. import main as main_module

    client = main_module.HyperMemoryClient(Config(api_key=key, api_url=api_url))
    try:
        client.overview()
    finally:
        client.close()


@app.command(
    epilog="""[bold]Browser login (OAuth 2.1 + PKCE)[/bold]
  hm login
  1. Opens your default browser to the HyperMemory sign-in page
  2. You sign in there
  3. The browser hands the code to the CLI on 127.0.0.1
  4. Tokens are stored in the OS keyring (or the 0600 config file) and refresh automatically

  If the page you land on after signing in fails to load, paste its full URL
  into the terminal: the CLI accepts it while it waits for the callback.

[bold]Sign in from another device (SSH, remote or headless machines)[/bold]
  hm login --no-browser
  1. Open the printed URL in a browser on any device and sign in
  2. The browser then lands on a 127.0.0.1 page that fails to load; that is expected
  3. Copy the full URL from its address bar and paste it into the terminal

  This mode is chosen automatically when no browser can be opened here
  (an SSH session or no display).

[bold]API key login[/bold]
  hm login --api-key hm_YOUR_KEY
  echo "$KEY" | hm login --api-key        # read from stdin
  hm login --api-key                      # hidden prompt

  The key is checked with an authenticated request before it is saved.
  Create keys at https://app.hypermemory.io/api-keys""",
)
def login(
    api_key: bool = typer.Option(
        False,
        "--api-key",
        help="Log in with an API key instead of the browser (KEY argument, stdin, or prompt).",
    ),
    no_browser: bool = typer.Option(
        False,
        "--no-browser",
        help="Do not open a browser: sign in on any device, then paste the URL you land on.",
    ),
    timeout: float = typer.Option(
        LOGIN_TIMEOUT_SECONDS,
        "--timeout",
        min=1,
        help="Seconds to wait for the browser sign-in to finish.",
    ),
    key: str | None = typer.Argument(
        None,
        metavar="[KEY]",
        help="The API key (with --api-key). Omit to read stdin or be prompted, keeping it out of shell history.",
        show_default=False,
    ),
):
    """Sign in: in your browser, from another device, or with an API key."""
    if key is not None and not api_key:
        raise typer.BadParameter("a KEY argument needs --api-key", param_hint="KEY")
    if api_key and no_browser:
        raise typer.BadParameter("--no-browser applies to the browser login, not --api-key", param_hint="--no-browser")
    if api_key:
        secret = _read_api_key(key)
        stored = load_stored()
        api_url = resolve_api_url(stored)
        _validate_api_key(secret, api_url)
        store = save_config(
            api_key=secret,
            api_url=api_url,
            access_token=stored.get("access_token", ""),
            refresh_token=stored.get("refresh_token", ""),
            client_id=stored.get("client_id", ""),
        )
        if output.json_mode():
            output.emit({"status": "logged_in", "auth_type": "api_key", "credential_store": store, "api_url": api_url})
        else:
            err.print(f"[green]Logged in with API key.[/green] Stored in {_store_label(store)}.")
        return

    had_key = bool(load_stored().get("api_key"))
    store = login_pkce(no_browser=no_browser, timeout=timeout)
    if os.environ.get("HYPERMEMORY_API_KEY"):
        err.print("[yellow]$HYPERMEMORY_API_KEY is set and overrides this sign-in.[/yellow] Unset it to use it.")
    if output.json_mode():
        output.emit({"status": "logged_in", "auth_type": "oauth", "credential_store": store})
    else:
        err.print(f"[green]Logged in successfully.[/green] Tokens stored in {_store_label(store)}.")
        if had_key:
            err.print("The API key stored before was removed; it would have overridden this sign-in.")


def _store_label(store: str) -> str:
    return "the OS keyring" if store == "keyring" else f"{CONFIG_FILE} (mode 0600)"


@app.command()
def logout():
    """Sign out on this computer; a saved API key is kept.

    Removes the OAuth access token, refresh token, and client ID from the
    keyring and the config file. A saved API key (if any) is kept; remove
    it with `hm config --clear-key`.
    """
    clear_tokens()
    if output.json_mode():
        output.emit({"status": "logged_out"})
        return
    err.print("[green]Logged out.[/green] Run [bold]hm login[/bold] to re-authenticate.")


@app.command(
    epilog="""[bold]Examples[/bold]
  hm config
  hm config --set-key hm_abc123xyz
  hm config --clear-key
  hm config --set-url https://custom.api.endpoint.io""",
)
def config(
    set_key: str | None = typer.Option(
        None,
        "--set-key",
        help="Save an API key without validating it (prefer `hm login --api-key`).",
    ),
    clear_key: bool = typer.Option(
        False,
        "--clear-key",
        help="Remove the saved API key.",
    ),
    set_url: str | None = typer.Option(
        None,
        "--set-url",
        help="Override the API endpoint URL.",
    ),
):
    """Show or change the settings of hm.

    Without arguments, prints the auth method, masked credential, API URL
    and credential store as JSON. Auth priority: $HYPERMEMORY_API_KEY >
    stored API key > stored OAuth token; $HYPERMEMORY_API_URL overrides the
    stored URL.
    """
    if set_key and clear_key:
        raise typer.BadParameter("use --set-key or --clear-key, not both", param_hint="--set-key/--clear-key")
    if set_key or set_url or clear_key:
        existing = load_stored()
        key = "" if clear_key else (set_key or existing.get("api_key", ""))
        url = (set_url or existing.get("api_url") or DEFAULT_API_URL).rstrip("/")
        if set_url and not key and not existing.get("access_token"):
            raise HyperMemoryError(
                "no credentials saved yet: run `hm login` or `hm login --api-key` first",
                exit_code=ExitCode.AUTH,
                code="no_credentials",
            )
        store = save_config(
            api_key=key,
            api_url=url,
            access_token=existing.get("access_token", ""),
            refresh_token=existing.get("refresh_token", ""),
            client_id=existing.get("client_id", ""),
        )
        if output.json_mode():
            output.emit({"status": "saved", "credential_store": store, "api_url": url})
        else:
            err.print(f"[green]Config saved[/green] ({_store_label(store)})")
        return

    from .. import main as main_module

    cfg = main_module.load_config()
    auth_type = "api_key" if cfg.api_key else ("oauth" if cfg.access_token else "none")
    source = "env" if os.environ.get("HYPERMEMORY_API_KEY") else credential_store()
    _out(
        {
            "auth_type": auth_type,
            "credential": cfg.masked_key(),
            "api_url": cfg.api_url,
            "credential_store": source,
        }
    )
