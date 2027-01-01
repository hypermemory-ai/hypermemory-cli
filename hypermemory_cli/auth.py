"""OAuth 2.1 + PKCE flow for `hm login`.

Uses the HyperMemory OAuth Authorization Server (same flow as Claude Desktop):
  1. Dynamic client registration  (POST /register)
  2. Browser-based authorization  (GET /authorize)
  3. Token exchange               (POST /token)

The redirect URI is a loopback address (http://127.0.0.1:<port>, RFC 8252).
Two ways bring the authorization code back to the CLI:

* the local callback server on that port, when the browser runs on this
  machine;
* paste-back: the user copies the URL of the page the browser lands on (it
  fails to load when the browser is on another device) and pastes it into the
  terminal. `hm login --no-browser` uses only this; it is also chosen when no
  browser can be opened here (SSH session or no display).

In the normal mode both run at once and the first answer wins.
"""

from __future__ import annotations

import base64
import hashlib
import html
import http.server
import os
import queue
import re
import secrets
import socket
import sys
import threading
import time
import urllib.parse
import webbrowser
from typing import Any, TextIO

import httpx

from .config import load_stored, resolve_api_url, save_config
from .errors import ExitCode, HyperMemoryError
from .tasks import LINE

# How long `hm login` waits for the sign-in to finish. The server keeps a
# pending sign-in for 10 minutes (browser_oauth::sessions::begin_login).
LOGIN_TIMEOUT_SECONDS = 600.0

# How long until `hm login` says what to do when no page opened. Most people are signed in before that.
HELP_AFTER_SECONDS = 15.0

SCOPES = "memory:read memory:write memory:admin"

# webbrowser controllers that run inside this terminal instead of opening a
# graphical browser: launching one would take over the terminal.
_TEXT_BROWSERS = frozenset({"www-browser", "lynx", "links", "elinks", "w3m", "browsh"})

# An authorization code is an opaque URL-safe token.
_BARE_CODE = re.compile(r"[A-Za-z0-9._~-]+")


def _body(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except ValueError:
        return resp.text


def _say(message: str = "", *, end: str = "\n") -> None:
    print(message, file=sys.stderr, end=end, flush=True)


def _generate_pkce() -> tuple[str, str]:
    """Generate PKCE code_verifier and code_challenge (S256)."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _new_state() -> str:
    """The anti-CSRF `state` value sent to /authorize and expected back."""
    return secrets.token_urlsafe(32)


def _get_api_url() -> str:
    """Resolve the API URL: $HYPERMEMORY_API_URL, the stored URL, or the default."""
    return resolve_api_url()


# ── Headless detection ─────────────────────────────────────────


def browser_unavailable(env: dict[str, str] | None = None, platform: str | None = None) -> str | None:
    """Why no browser can be opened on this machine for sign-in, or None.

    An SSH session without a forwarded display, or a Linux/BSD machine with no
    X11/Wayland display, cannot show a browser to the user; neither can a
    machine whose only browser is a text-mode one."""
    env = dict(os.environ) if env is None else env
    platform = sys.platform if platform is None else platform
    has_display = any(env.get(name) for name in ("DISPLAY", "WAYLAND_DISPLAY", "MIR_SOCKET"))
    in_ssh = any(env.get(name) for name in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"))
    if in_ssh and not has_display:
        return "this is an SSH session without a display"
    if not platform.startswith(("darwin", "win", "cygwin")) and not has_display:
        return "no display is available"
    try:
        controller = webbrowser.get()
    except webbrowser.Error:
        return "no web browser was found"
    if getattr(controller, "name", "") in _TEXT_BROWSERS:
        return "the only browser here is a text-mode browser"
    return None


def _open_browser(url: str) -> bool:
    try:
        return bool(webbrowser.open(url))
    except webbrowser.Error:
        return False


# ── Answers from the authorization server ──────────────────────


def _code_from_params(params: dict[str, str], expected_state: str) -> str:
    """The authorization code in a redirect's query parameters, after checking
    `state` and surfacing an `error` the server sent instead of a code."""
    state = params.get("state")
    if state is not None and not secrets.compare_digest(state, expected_state):
        raise HyperMemoryError(
            "state mismatch: this URL belongs to a different sign-in attempt. Run `hm login` again "
            "and use the URL printed by that run.",
            exit_code=ExitCode.AUTH,
            code="state_mismatch",
        )
    error = params.get("error")
    if error:
        description = params.get("error_description", "")
        detail = f"{error} ({description})" if description else error
        raise HyperMemoryError(
            f"sign-in failed: the authorization server answered {detail}. Run `hm login` again.",
            exit_code=ExitCode.AUTH,
            code="access_denied" if error == "access_denied" else "authorization_error",
        )
    code = params.get("code")
    if not code:
        raise HyperMemoryError(
            "the URL has no authorization code. Paste the URL of the page the browser lands on after "
            "you sign in, not the sign-in URL itself.",
            exit_code=ExitCode.AUTH,
            code="no_code",
        )
    if state is None:
        raise HyperMemoryError(
            "the URL has a code but no state, so it cannot be matched to this sign-in. Paste the full "
            "URL from the address bar, or only the value of its code parameter.",
            exit_code=ExitCode.AUTH,
            code="state_mismatch",
        )
    return code


def parse_pasted_response(text: str, expected_state: str) -> str:
    """The authorization code in what the user pasted: the full redirect URL
    (or its query string), or the bare code."""
    text = text.strip().strip("'\"<>")
    if not text:
        raise HyperMemoryError("nothing was pasted", exit_code=ExitCode.AUTH, code="no_code")
    if _BARE_CODE.fullmatch(text):
        return text
    query = urllib.parse.urlsplit(text).query if "://" in text else text.split("?", 1)[-1]
    params = dict(urllib.parse.parse_qsl(query, keep_blank_values=True))
    if not params:
        raise HyperMemoryError(
            "the pasted text is neither a URL with a code nor a code. Copy the full URL from the "
            "address bar of the page the browser lands on.",
            exit_code=ExitCode.AUTH,
            code="no_code",
        )
    return _code_from_params(params, expected_state)


# ── Local callback server and pasted input ─────────────────────


class _CallbackHandler(http.server.BaseHTTPRequestHandler):
    """Receives the browser's redirect on 127.0.0.1 and hands its query
    parameters to the waiting login."""

    server: _CallbackServer

    def do_GET(self) -> None:
        params = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query, keep_blank_values=True))
        if not params.get("code") and not params.get("error"):
            # Not the authorization redirect (e.g. /favicon.ico).
            self.send_response(404)
            self.end_headers()
            return
        if params.get("code"):
            status, title, text = 200, "Signed in", "You can close this tab and return to the terminal."
        else:
            error = params.get("error_description") or params.get("error", "")
            status, title, text = 400, "Sign-in failed", f"The authorization server answered: {error}"
        page = (
            "<html><body style='font-family:system-ui;text-align:center;padding:40px'>"
            f"<h2>{html.escape(title)}</h2><p>{html.escape(text)}</p></body></html>"
        ).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.end_headers()
        self.wfile.write(page)
        self.server.events.put(("callback", params))

    def log_message(self, format: str, *args: Any) -> None:
        pass


class _CallbackServer(http.server.HTTPServer):
    """The loopback listener on a free port, served from a daemon thread."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _CallbackHandler)
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return int(self.server_address[1])

    def start(self, events: queue.Queue[tuple[str, Any]]) -> None:
        self.events = events
        self._thread = threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self._thread.start()

    def close(self) -> None:
        if self._thread is not None:
            self.shutdown()
            self._thread.join(timeout=5)
        self.server_close()


def _free_loopback_port() -> int:
    """A loopback port for the redirect URI when no listener is kept on it."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _read_lines(stream: TextIO, events: queue.Queue[tuple[str, Any]]) -> None:
    """Forward every line of `stream` as a paste event, then signal EOF."""
    try:
        for line in iter(stream.readline, ""):
            events.put(("paste", line))
    except (OSError, ValueError):
        pass
    events.put(("eof", None))


def _wait_for_code(
    events: queue.Queue[tuple[str, Any]],
    server: _CallbackServer | None,
    stream: TextIO,
    expected_state: str,
    timeout: float,
) -> str:
    """The first authorization code to arrive on `events`, from the running
    callback server (when there is one) or pasted on `stream`; blank pasted
    lines are ignored."""
    threading.Thread(target=_read_lines, args=(stream, events), daemon=True).start()
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        try:
            if remaining <= 0:
                raise queue.Empty
            kind, payload = events.get(timeout=remaining)
        except queue.Empty:
            raise HyperMemoryError(
                f"timed out after {timeout:g}s waiting for the sign-in to finish. Run `hm login` again "
                "(use `hm login --no-browser` when the browser is on another device).",
                exit_code=ExitCode.INCOMPLETE,
                code="login_timeout",
            ) from None
        if kind == "callback":
            return _code_from_params(payload, expected_state)
        if kind == "paste":
            if payload.strip():
                return parse_pasted_response(payload, expected_state)
            if server is None:
                _say("Paste the URL (or the code): ", end="")
            continue
        # EOF on stdin: only the callback server can still answer.
        if server is None:
            raise HyperMemoryError(
                "no sign-in URL was pasted (standard input was closed). Run `hm login --no-browser` "
                "in an interactive terminal, or use `hm login --api-key`.",
                exit_code=ExitCode.AUTH,
                code="no_code",
            )


# ── Requests to the authorization server ───────────────────────


def _register_client(api_url: str, redirect_uri: str) -> str:
    """Dynamic client registration (RFC 7591); returns the client_id."""
    try:
        reg_resp = httpx.post(
            f"{api_url}/register",
            json={
                "client_name": "HyperMemory CLI",
                "redirect_uris": [redirect_uri],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            },
            timeout=15.0,
        )
        reg_resp.raise_for_status()
        return str(reg_resp.json()["client_id"])
    except httpx.HTTPStatusError as exc:
        raise HyperMemoryError.from_response(exc.response.status_code, _body(exc.response)) from exc
    except httpx.TransportError as exc:
        raise HyperMemoryError(
            f"cannot reach the authorization server: {exc}", exit_code=ExitCode.NETWORK, code="network_error"
        ) from exc
    except (KeyError, ValueError, TypeError) as exc:
        raise HyperMemoryError(f"invalid OAuth client registration answer: {exc}", code="invalid_response") from exc


def authorize_url(api_url: str, client_id: str, redirect_uri: str, challenge: str, state: str) -> str:
    query = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
            "scope": SCOPES,
        }
    )
    return f"{api_url}/authorize?{query}"


def _exchange_code(api_url: str, client_id: str, redirect_uri: str, code: str, verifier: str) -> dict[str, Any]:
    """POST /token with the code and the PKCE verifier. The redirect_uri must
    be the one sent to /authorize (the server compares them exactly)."""
    try:
        resp = httpx.post(
            f"{api_url}/token",
            headers={"Content-Type": "application/json"},
            json={
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": verifier,
                "client_id": client_id,
                "redirect_uri": redirect_uri,
            },
            timeout=15.0,
        )
        resp.raise_for_status()
        data = resp.json()
    except httpx.HTTPStatusError as exc:
        body = _body(exc.response)
        if isinstance(body, dict) and body.get("error") == "invalid_grant":
            raise HyperMemoryError(
                "the authorization code was rejected: it is wrong, already used, or expired (a code is "
                "valid for 5 minutes). Run `hm login` again.",
                exit_code=ExitCode.AUTH,
                code="invalid_grant",
                status=exc.response.status_code,
                body=body,
            ) from exc
        error = HyperMemoryError.from_response(exc.response.status_code, body)
        error.exit_code = ExitCode.AUTH
        raise error from exc
    except httpx.TransportError as exc:
        raise HyperMemoryError(
            f"cannot reach the token endpoint: {exc}", exit_code=ExitCode.NETWORK, code="network_error"
        ) from exc
    except ValueError as exc:
        raise HyperMemoryError(f"invalid token answer: {exc}", code="invalid_response") from exc
    if not isinstance(data, dict) or not data.get("access_token"):
        raise HyperMemoryError("no access_token in the token answer", exit_code=ExitCode.AUTH, code="no_token")
    return data


# ── hm login ───────────────────────────────────────────────────


def _print_paste_instructions(url: str, redirect_uri: str) -> None:
    _say(f"\n{LINE}\nYOUR TURN: sign in to HyperMemory\n")
    _say("Open this URL in a browser on any device and sign in:")
    _say()
    _say(f"  {url}")
    _say()
    _say(f"After you sign in, the browser is sent to {redirect_uri}/?code=... and that page fails")
    _say('to load (for example "This site can\'t be reached"). That is expected.')
    _say("Copy the full URL from the browser's address bar and paste it here.")
    _say()


def _say_how_to_go_on(url: str) -> None:
    _say(f"No page? Open this one: {url}")
    _say("If the last page fails to load, copy its address, paste it here and press Enter.")


def login_pkce(
    *,
    no_browser: bool = False,
    timeout: float = LOGIN_TIMEOUT_SECONDS,
    stdin: TextIO | None = None,
) -> str:
    """Run the OAuth 2.1 + PKCE login and save the tokens; returns the
    credential store used ("keyring" or "file").

    With `no_browser`, or when no browser can be opened here, the code comes
    only from a pasted URL. Otherwise the local callback server and a pasted
    URL race, and the first to arrive within `timeout` seconds wins."""
    api_url = _get_api_url()
    verifier, challenge = _generate_pkce()
    state = _new_state()
    stream = sys.stdin if stdin is None else stdin

    reason = None if no_browser else browser_unavailable()
    server = None if no_browser or reason else _CallbackServer()
    help_later: threading.Timer | None = None
    try:
        redirect_uri = f"http://127.0.0.1:{server.port if server else _free_loopback_port()}"
        client_id = _register_client(api_url, redirect_uri)
        url = authorize_url(api_url, client_id, redirect_uri, challenge, state)
        events: queue.Queue[tuple[str, Any]] = queue.Queue()
        if server is not None:
            # Serve before the browser opens: a signed-in browser redirects at once.
            server.start(events)
        if server is None:
            if reason:
                _say(f"Cannot open a browser here ({reason}); sign in from another device instead.")
            _print_paste_instructions(url, redirect_uri)
            _say("Paste the URL (or the code): ", end="")
        elif _open_browser(url):
            _say(f"\n{LINE}\nYOUR TURN: sign in to HyperMemory\n")
            _say("  Sign in on the page that just opened in your browser.")
            _say(f"  You don't have to come back here: this continues by itself.\n{LINE}\n")
            help_later = threading.Timer(HELP_AFTER_SECONDS, _say_how_to_go_on, (url,))
            help_later.daemon = True
            help_later.start()
        else:
            _say("Could not open a browser; sign in from any device instead.")
            _print_paste_instructions(url, redirect_uri)
            _say("Paste the URL (or the code): ", end="")
        code = _wait_for_code(events, server, stream, state, timeout)
    finally:
        if help_later is not None:
            help_later.cancel()
        if server is not None:
            server.close()

    data = _exchange_code(api_url, client_id, redirect_uri, code, verifier)
    # A stored API key would override these tokens, so the account signed in to here would never be
    # used. The newest sign-in is the one the user means: the key is removed.
    return save_config(
        api_url=api_url,
        access_token=data["access_token"],
        refresh_token=data.get("refresh_token", ""),
        client_id=client_id,
    )


REFRESH_TIMEOUT = 15.0


def refresh_session(*, timeout: float = REFRESH_TIMEOUT) -> str | None:
    """Refresh the access token using the stored refresh token.

    The new tokens are saved through save_config (OS keyring when usable, else
    the 0600 config file). Returns the new access_token or None on failure."""
    cfg = load_stored()
    rt = cfg.get("refresh_token")
    if not rt:
        return None

    api_url = resolve_api_url(cfg)
    client_id = cfg.get("client_id", "")

    try:
        resp = httpx.post(
            f"{api_url}/token",
            headers={"Content-Type": "application/json"},
            json={
                "grant_type": "refresh_token",
                "refresh_token": rt,
                "client_id": client_id,
            },
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception:
        return None

    new_at = data.get("access_token", "")
    new_rt = data.get("refresh_token", rt)
    if new_at:
        save_config(
            api_key=cfg.get("api_key", ""),
            api_url=api_url,
            access_token=new_at,
            refresh_token=new_rt,
            client_id=client_id,
        )
    return new_at or None
