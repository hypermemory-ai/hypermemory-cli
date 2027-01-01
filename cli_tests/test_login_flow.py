"""`hm login` OAuth flow: paste-back (--no-browser and automatic headless
mode), the callback/paste race in the normal mode, and its errors. The
authorization server is mocked with respx; the browser is simulated."""

from __future__ import annotations

import base64
import hashlib
import json
import threading
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

import httpx
import pytest
import respx

from cli_tests.conftest import make_runner
from hypermemory_cli import auth
from hypermemory_cli.auth import browser_unavailable, login_pkce, parse_pasted_response
from hypermemory_cli.config import load_config, save_config
from hypermemory_cli.errors import ExitCode, HyperMemoryError
from hypermemory_cli.main import app
from hypermemory_cli.tasks import LINE

API = "https://auth.example.test"
STATE = "fixed-state-value"
runner = make_runner()


@pytest.fixture(autouse=True)
def oauth_env(tmp_path, monkeypatch):
    """A temp HOME, the mocked server's URL, and a fixed state value."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HYPERMEMORY_API_URL", API)
    monkeypatch.setattr(auth, "_new_state", lambda: STATE)
    for name in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"):
        monkeypatch.delenv(name, raising=False)


class Server:
    """The mocked /register and /token, recording what the CLI sent."""

    def __init__(self, mock: respx.MockRouter, token_response: httpx.Response | None = None) -> None:
        self.redirect_uri: str | None = None
        self.token_body: dict | None = None
        self.token_response = token_response or httpx.Response(
            200, json={"access_token": "at_new", "refresh_token": "rt_new", "token_type": "Bearer"}
        )
        self.register = mock.post(f"{API}/register").mock(side_effect=self._register)
        self.token = mock.post(f"{API}/token").mock(side_effect=self._token)

    def _register(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.redirect_uri = body["redirect_uris"][0]
        return httpx.Response(201, json={"client_id": "cid_cli", "redirect_uris": body["redirect_uris"]})

    def _token(self, request: httpx.Request) -> httpx.Response:
        self.token_body = json.loads(request.content)
        return self.token_response

    def landing_url(self, **params: str) -> str:
        """The URL the browser lands on after sign-in (the server's redirect)."""
        assert self.redirect_uri is not None, "/register was not called before the paste"
        return f"{self.redirect_uri}/?{urllib.parse.urlencode(params)}"


class Paste:
    """A stdin whose first line is computed when the CLI reads it, i.e. after
    /register, as when a user pastes the URL after signing in."""

    def __init__(self, *make_lines) -> None:
        self._pending = list(make_lines)

    def readline(self) -> str:
        if not self._pending:
            return ""
        line = self._pending.pop(0)
        return (line() if callable(line) else line) + "\n"


class BlockingStdin:
    """A terminal nobody types into: readline blocks until released."""

    def __init__(self) -> None:
        self.release = threading.Event()

    def readline(self) -> str:
        self.release.wait(10)
        return ""


def _challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def _authorize_params(err: str) -> dict[str, str]:
    line = next(part.strip() for part in err.splitlines() if "/authorize?" in part)
    return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(line).query))


# ── Paste-back flow (--no-browser) ────────────────────────────


def test_no_browser_full_url_exchanges_code_and_saves_tokens(capsys, memory_keyring, monkeypatch):
    opened = []
    monkeypatch.setattr(webbrowser, "open", lambda *args, **_kwargs: opened.append(args) or True)
    with respx.mock(assert_all_called=True) as mock:
        server = Server(mock)
        store = login_pkce(
            no_browser=True,
            timeout=5,
            stdin=Paste(lambda: server.landing_url(code="code-123", state=STATE)),
        )
    err = capsys.readouterr().err
    assert store == "keyring"
    assert opened == []
    assert "Copy the full URL" in err and "fails" in err

    params = _authorize_params(err)
    assert params["redirect_uri"] == server.redirect_uri
    assert server.redirect_uri.startswith("http://127.0.0.1:")
    assert params["state"] == STATE
    assert params["code_challenge_method"] == "S256"
    assert params["client_id"] == "cid_cli"
    assert params["scope"] == "memory:read memory:write memory:admin"

    body = server.token_body
    assert body["grant_type"] == "authorization_code"
    assert body["code"] == "code-123"
    assert body["client_id"] == "cid_cli"
    assert body["redirect_uri"] == server.redirect_uri  # identical to /register and /authorize
    assert _challenge(body["code_verifier"]) == params["code_challenge"]

    cfg = load_config()
    assert cfg.access_token == "at_new" and cfg.refresh_token == "rt_new"
    assert cfg.api_url == API
    assert memory_keyring.store  # tokens went to the (in-memory) keyring


def test_no_browser_accepts_a_bare_code_after_blank_lines(capsys):
    with respx.mock(assert_all_called=True) as mock:
        server = Server(mock)
        login_pkce(no_browser=True, timeout=5, stdin=Paste("", "   ", "bare-code_456"))
    assert server.token_body["code"] == "bare-code_456"
    assert load_config().access_token == "at_new"


def test_no_browser_wrong_state_is_refused_before_token(capsys):
    with respx.mock(assert_all_called=False) as mock:
        server = Server(mock)
        with pytest.raises(HyperMemoryError) as excinfo:
            login_pkce(
                no_browser=True,
                timeout=5,
                stdin=Paste(lambda: server.landing_url(code="code-123", state="someone-elses")),
            )
        assert not server.token.called
    assert excinfo.value.code == "state_mismatch"
    assert excinfo.value.exit_code == ExitCode.AUTH
    assert "different sign-in attempt" in excinfo.value.message


def test_no_browser_error_url_is_reported(capsys):
    with respx.mock(assert_all_called=False) as mock:
        server = Server(mock)
        with pytest.raises(HyperMemoryError) as excinfo:
            login_pkce(
                no_browser=True,
                timeout=5,
                stdin=Paste(
                    lambda: server.landing_url(
                        error="access_denied", error_description="The user cancelled", state=STATE
                    )
                ),
            )
        assert not server.token.called
    assert excinfo.value.code == "access_denied"
    assert excinfo.value.exit_code == ExitCode.AUTH
    assert "access_denied (The user cancelled)" in excinfo.value.message


def test_no_browser_expired_code_explains_and_saves_nothing(capsys):
    expired = httpx.Response(
        400, json={"error": "invalid_grant", "error_description": "The authorization code is invalid or has expired."}
    )
    with respx.mock(assert_all_called=True) as mock:
        server = Server(mock, token_response=expired)
        with pytest.raises(HyperMemoryError) as excinfo:
            login_pkce(no_browser=True, timeout=5, stdin=Paste(lambda: server.landing_url(code="old", state=STATE)))
    assert excinfo.value.code == "invalid_grant"
    assert excinfo.value.exit_code == ExitCode.AUTH
    assert "expired" in excinfo.value.message and "hm login" in excinfo.value.message
    with pytest.raises(HyperMemoryError):
        load_config()


def test_no_browser_token_server_error_is_an_auth_failure(capsys):
    with respx.mock(assert_all_called=True) as mock:
        server = Server(mock, token_response=httpx.Response(503, json={"error": "temporarily_unavailable"}))
        with pytest.raises(HyperMemoryError) as excinfo:
            login_pkce(no_browser=True, timeout=5, stdin=Paste(lambda: server.landing_url(code="c", state=STATE)))
    assert excinfo.value.code == "temporarily_unavailable"
    assert excinfo.value.exit_code == ExitCode.AUTH


def test_no_browser_closed_stdin_fails_clearly(capsys):
    with respx.mock(assert_all_called=False) as mock:
        server = Server(mock)
        with pytest.raises(HyperMemoryError) as excinfo:
            login_pkce(no_browser=True, timeout=5, stdin=Paste())
        assert not server.token.called
    assert excinfo.value.code == "no_code"
    assert "standard input was closed" in excinfo.value.message


def test_cli_no_browser_end_to_end(memory_keyring):
    """`hm login --no-browser` through the CLI, pasting on its stdin."""
    with respx.mock(assert_all_called=True) as mock:
        server = Server(mock)
        # The redirect port is only known after /register; read it lazily.
        stdin = Paste(lambda: server.landing_url(code="cli-code", state=STATE))
        original = login_pkce

        def run(**kwargs):
            return original(stdin=stdin, **kwargs)

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("hypermemory_cli.commands.auth.login_pkce", run)
            result = runner.invoke(app, ["--json", "login", "--no-browser", "--timeout", "5"])
    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout) == {"status": "logged_in", "auth_type": "oauth", "credential_store": "keyring"}
    assert server.token_body["code"] == "cli-code"
    assert load_config().access_token == "at_new"


def test_browser_login_replaces_a_stored_api_key(memory_keyring, monkeypatch):
    """The key would win over the tokens, so hm would stay on the account the user just left."""
    save_config(api_key="hm_old_account", api_url=API)
    original = login_pkce
    with respx.mock(assert_all_called=True) as mock:
        server = Server(mock)
        stdin = Paste(lambda: server.landing_url(code="c", state=STATE))
        monkeypatch.setattr("hypermemory_cli.commands.auth.login_pkce", lambda **kw: original(stdin=stdin, **kw))
        result = runner.invoke(app, ["login", "--no-browser", "--timeout", "5"])
    assert result.exit_code == 0, result.stderr
    assert "API key stored before was removed" in result.stderr
    cfg = load_config()
    assert cfg.api_key == "" and cfg.access_token == "at_new"


def test_cli_rejects_no_browser_with_api_key():
    result = runner.invoke(app, ["login", "--api-key", "--no-browser", "hm_x"])
    assert result.exit_code == ExitCode.USAGE


def test_login_help_documents_both_headless_options():
    result = runner.invoke(app, ["login", "--help"], env={"COLUMNS": "200"})
    assert result.exit_code == 0
    assert "--no-browser" in result.stdout and "--api-key" in result.stdout
    assert "any device that has a browser" not in result.stdout


# ── Pasted input parsing ──────────────────────────────────────


@pytest.mark.parametrize(
    "pasted",
    [
        f"http://127.0.0.1:53123/?code=abc&state={STATE}",
        f"  '127.0.0.1:53123/?code=abc&state={STATE}'  ",
        f"?code=abc&state={STATE}",
        f"code=abc&state={STATE}",
        "abc",
    ],
)
def test_parse_pasted_response_forms(pasted):
    assert parse_pasted_response(pasted, STATE) == "abc"


def test_parse_pasted_sign_in_url_is_not_a_code():
    with pytest.raises(HyperMemoryError) as excinfo:
        parse_pasted_response(f"{API}/authorize?response_type=code&client_id=x&state={STATE}", STATE)
    assert excinfo.value.code == "no_code"
    assert "not the sign-in URL" in excinfo.value.message


def test_parse_pasted_code_without_state_is_refused():
    with pytest.raises(HyperMemoryError) as excinfo:
        parse_pasted_response("http://127.0.0.1:53123/?code=abc", STATE)
    assert excinfo.value.code == "state_mismatch"


# ── Headless detection ────────────────────────────────────────


class _Controller:
    def __init__(self, name: str) -> None:
        self.name = name


@pytest.mark.parametrize(
    ("env", "platform", "expected"),
    [
        ({"SSH_CONNECTION": "1.2.3.4 5 6.7.8.9 22"}, "linux", "SSH session"),
        ({"SSH_TTY": "/dev/pts/0"}, "darwin", "SSH session"),
        ({}, "linux", "no display"),
        ({}, "freebsd14", "no display"),
        ({"DISPLAY": ":0"}, "linux", None),
        ({"WAYLAND_DISPLAY": "wayland-0"}, "linux", None),
        ({"SSH_CONNECTION": "x", "DISPLAY": "localhost:10.0"}, "linux", None),
        ({}, "darwin", None),
        ({}, "win32", None),
    ],
)
def test_browser_unavailable_by_environment(monkeypatch, env, platform, expected):
    monkeypatch.setattr(webbrowser, "get", lambda *_args: _Controller("default"))
    reason = browser_unavailable(env, platform)
    if expected is None:
        assert reason is None
    else:
        assert expected in reason


def test_browser_unavailable_without_any_browser(monkeypatch):
    def missing(*args):
        raise webbrowser.Error("could not locate runnable browser")

    monkeypatch.setattr(webbrowser, "get", missing)
    assert "no web browser" in browser_unavailable({}, "darwin")


def test_browser_unavailable_with_only_a_text_browser(monkeypatch):
    monkeypatch.setattr(webbrowser, "get", lambda *_args: _Controller("w3m"))
    assert "text-mode" in browser_unavailable({"DISPLAY": ":0"}, "linux")


def test_ssh_session_picks_paste_mode_automatically(capsys, monkeypatch):
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 50000 10.0.0.2 22")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("MIR_SOCKET", raising=False)

    def must_not_open(*args, **kwargs):
        raise AssertionError("a browser must not be opened in an SSH session")

    monkeypatch.setattr(webbrowser, "open", must_not_open)
    monkeypatch.setattr(auth, "_CallbackServer", must_not_open)
    with respx.mock(assert_all_called=True) as mock:
        server = Server(mock)
        login_pkce(timeout=5, stdin=Paste(lambda: server.landing_url(code="ssh-code", state=STATE)))
    err = capsys.readouterr().err
    assert "Cannot open a browser here (this is an SSH session without a display)" in err
    assert server.token_body["code"] == "ssh-code"


# ── Normal mode: callback and paste race ──────────────────────


class FakeBrowser:
    """webbrowser.open that 'signs in' and then requests the loopback
    redirect, as a browser on this machine does."""

    def __init__(self, params: dict[str, str]) -> None:
        self.params = params
        self.responses: list[tuple[int, str]] = []
        self._visits: list[threading.Thread] = []

    def open(self, url: str, *_args, **_kwargs) -> bool:
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        target = f"{query['redirect_uri']}/?{urllib.parse.urlencode({**self.params, 'state': query['state']})}"
        visit = threading.Thread(target=self._visit, args=(target,), daemon=True)
        self._visits.append(visit)
        visit.start()
        return True

    def _visit(self, target: str) -> None:
        try:
            with urllib.request.urlopen(target, timeout=5) as resp:
                self.responses.append((resp.status, resp.read().decode()))
        except urllib.error.HTTPError as exc:
            self.responses.append((exc.code, exc.read().decode()))

    def pages(self) -> list[tuple[int, str]]:
        """The pages the browser was shown, once every visit has finished."""
        for visit in self._visits:
            visit.join(5)
        return self.responses


@pytest.fixture
def desktop(monkeypatch):
    monkeypatch.setattr(auth, "browser_unavailable", lambda: None)


def test_callback_wins_when_the_browser_is_local(capsys, monkeypatch, desktop):
    """The sign-in is set apart as the person's turn, and asks nothing: hm sees by itself when it is done."""
    browser = FakeBrowser({"code": "callback-code"})
    monkeypatch.setattr(webbrowser, "open", browser.open)
    stdin = BlockingStdin()
    try:
        with respx.mock(assert_all_called=True) as mock:
            server = Server(mock)
            login_pkce(timeout=5, stdin=stdin)
    finally:
        stdin.release.set()
    assert server.token_body["code"] == "callback-code"
    assert server.token_body["redirect_uri"] == server.redirect_uri
    pages = browser.pages()
    assert pages and pages[0][0] == 200 and "Signed in" in pages[0][1]
    said = capsys.readouterr().err
    assert said.count(LINE) == 2 and "page that just opened" in said and "(y/n)" not in said


def test_a_person_without_a_page_is_told_how_to_go_on(capsys, monkeypatch, desktop):
    monkeypatch.setattr(webbrowser, "open", lambda *_args, **_kwargs: True)  # says yes, opens nothing
    monkeypatch.setattr("hypermemory_cli.auth.HELP_AFTER_SECONDS", 0.05)
    stdin = BlockingStdin()
    try:
        with respx.mock(assert_all_called=False) as mock:
            Server(mock)
            with pytest.raises(HyperMemoryError, match="timed out"):
                login_pkce(timeout=1, stdin=stdin)
    finally:
        stdin.release.set()
    said = capsys.readouterr().err
    assert "/authorize?" in said and "paste it here" in said


def test_paste_wins_when_the_callback_never_arrives(capsys, monkeypatch, desktop):
    monkeypatch.setattr(webbrowser, "open", lambda *_args, **_kwargs: True)  # opened elsewhere; no callback
    with respx.mock(assert_all_called=True) as mock:
        server = Server(mock)
        login_pkce(timeout=5, stdin=Paste(lambda: server.landing_url(code="pasted-code", state=STATE)))
    assert server.token_body["code"] == "pasted-code"


def test_closed_stdin_still_waits_for_the_callback(capsys, monkeypatch, desktop):
    browser = FakeBrowser({"code": "late-code"})

    def delayed_open(url: str, *args, **kwargs) -> bool:
        threading.Timer(0.3, browser.open, args=(url,)).start()
        return True

    monkeypatch.setattr(webbrowser, "open", delayed_open)
    with respx.mock(assert_all_called=True) as mock:
        server = Server(mock)
        login_pkce(timeout=5, stdin=Paste())  # EOF at once, as with `hm login < /dev/null`
    assert server.token_body["code"] == "late-code"


def test_callback_error_is_reported(capsys, monkeypatch, desktop):
    browser = FakeBrowser({"error": "invalid_request"})
    monkeypatch.setattr(webbrowser, "open", browser.open)
    with respx.mock(assert_all_called=False) as mock:
        server = Server(mock)
        with pytest.raises(HyperMemoryError) as excinfo:
            login_pkce(timeout=5, stdin=Paste())
        assert not server.token.called
    assert excinfo.value.code == "authorization_error"
    assert browser.pages()[0][0] == 400


def test_race_times_out_clearly(capsys, monkeypatch, desktop):
    monkeypatch.setattr(webbrowser, "open", lambda *_args, **_kwargs: True)
    with respx.mock(assert_all_called=False) as mock:
        server = Server(mock)
        with pytest.raises(HyperMemoryError) as excinfo:
            login_pkce(timeout=1, stdin=Paste())
        assert not server.token.called
    assert excinfo.value.code == "login_timeout"
    assert excinfo.value.exit_code == ExitCode.INCOMPLETE
    assert "--no-browser" in excinfo.value.message


def test_browser_that_cannot_open_switches_to_paste_instructions(capsys, monkeypatch, desktop):
    monkeypatch.setattr(webbrowser, "open", lambda *_args, **_kwargs: False)
    with respx.mock(assert_all_called=True) as mock:
        server = Server(mock)
        login_pkce(timeout=5, stdin=Paste(lambda: server.landing_url(code="fallback-code", state=STATE)))
    err = capsys.readouterr().err
    assert "Could not open a browser" in err and "Copy the full URL" in err
    assert server.token_body["code"] == "fallback-code"


def test_callback_listener_ignores_unrelated_requests(capsys, monkeypatch, desktop):
    """A favicon request to the loopback port does not end the wait."""
    browser = FakeBrowser({"code": "after-favicon"})

    def open_with_favicon(url: str, *args, **kwargs) -> bool:
        redirect = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))["redirect_uri"]
        try:
            urllib.request.urlopen(f"{redirect}/favicon.ico", timeout=5)
        except urllib.error.HTTPError as exc:
            assert exc.code == 404
        return browser.open(url)

    monkeypatch.setattr(webbrowser, "open", open_with_favicon)
    with respx.mock(assert_all_called=True) as mock:
        server = Server(mock)
        login_pkce(timeout=5, stdin=Paste())
    assert server.token_body["code"] == "after-favicon"
