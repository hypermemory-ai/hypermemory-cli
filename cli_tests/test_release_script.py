"""Tests for scripts/release.py: the token is checked before anything else, and is never shown or saved unchecked."""

from __future__ import annotations

import hashlib
import importlib.util
import sys
from pathlib import Path

import httpx
import pytest
import respx

pytest.importorskip("tomllib", reason="the release script needs Python 3.11")

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "release.py"
GOOD, OLD = "pypi-good", "pypi-old"


@pytest.fixture
def script():
    """Load the script as a module; it is not part of the installed package."""
    spec = importlib.util.spec_from_file_location("hm_release_script", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def keychain(script, monkeypatch):
    """Replace the system keychain with a dictionary."""
    saved: dict[tuple[str, str], str] = {}
    monkeypatch.setattr(script.keyring, "get_password", lambda service, user: saved.get((service, user)))
    monkeypatch.setattr(
        script.keyring, "set_password", lambda service, user, value: saved.update({(service, user): value})
    )
    return saved


@pytest.fixture
def pypi(script):
    """Answer like PyPI: 400 for the good token (the form is empty), 403 for every other one."""
    good = httpx.BasicAuth("__token__", GOOD)._auth_header

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400 if request.headers["authorization"] == good else 403)

    with respx.mock(assert_all_called=False) as mock:
        mock.post(script.UPLOAD_URL).mock(side_effect=answer)
        yield mock


def _terminal(script, monkeypatch, typed: str | None) -> None:
    """Pretend to be in a terminal where the person types this token, or to have no terminal at all."""
    monkeypatch.setattr(script.sys.stdin, "isatty", lambda: typed is not None, raising=False)
    monkeypatch.setattr(script.getpass, "getpass", lambda _prompt: typed)


def test_accepted_token_asks_nothing(script, keychain, pypi, monkeypatch):
    keychain[script.UPLOAD_URL, "__token__"] = GOOD
    monkeypatch.setattr(script.getpass, "getpass", lambda _prompt: pytest.fail("asked for a token"))
    script.ensure_token()


@pytest.mark.parametrize(("saved", "reason"), [(OLD, "refuses the token"), (None, "holds no PyPI token")])
def test_without_a_terminal_it_stops_and_says_why(script, keychain, pypi, monkeypatch, saved, reason):
    if saved:
        keychain[script.UPLOAD_URL, "__token__"] = saved
    _terminal(script, monkeypatch, None)
    with pytest.raises(script.ReleaseError, match=reason):
        script.ensure_token()


def test_new_token_is_checked_saved_and_never_printed(script, keychain, pypi, monkeypatch, capsys):
    keychain[script.UPLOAD_URL, "__token__"] = OLD
    _terminal(script, monkeypatch, f" {GOOD}\n")
    script.ensure_token()
    assert keychain[script.UPLOAD_URL, "__token__"] == GOOD
    shown = capsys.readouterr()
    assert GOOD not in shown.out + shown.err


@pytest.mark.parametrize("typed", ["not-a-token", "pypi-also-refused"])
def test_bad_new_token_is_not_saved(script, keychain, pypi, monkeypatch, typed):
    keychain[script.UPLOAD_URL, "__token__"] = OLD
    _terminal(script, monkeypatch, typed)
    with pytest.raises(script.ReleaseError, match="Nothing was saved"):
        script.ensure_token()
    assert keychain[script.UPLOAD_URL, "__token__"] == OLD


@respx.mock
def test_a_pypi_outage_is_not_read_as_a_bad_token(script):
    respx.post(script.UPLOAD_URL).respond(503)
    with pytest.raises(script.ReleaseError, match="503"):
        script.token_accepted(GOOD)


def test_old_credentials_in_the_environment_are_dropped(script, monkeypatch):
    monkeypatch.setenv("UV_PUBLISH_TOKEN", OLD)
    monkeypatch.setenv("TWINE_PASSWORD", OLD)
    check = "import os, sys; sys.exit(any(k.startswith(('UV_PUBLISH_', 'TWINE_')) for k in os.environ))"
    script.run(sys.executable, "-c", check)


@respx.mock
def test_other_files_on_pypi_than_the_ones_built_stop_the_release(script, monkeypatch, tmp_path):
    wheel = tmp_path / "a.whl"
    wheel.write_bytes(b"built here")
    url = f"{script.INDEX_URL}/pypi/{script.PROJECT}/1.0.0/json"
    monkeypatch.setattr(script, "PUBLISH_WAIT_SECONDS", -1)
    monkeypatch.setattr(script, "run", lambda *_command, **_options: None)
    served = {"filename": "a.whl", "digests": {"sha256": hashlib.sha256(b"something else").hexdigest()}}
    respx.get(url).respond(json={"urls": [served]})
    with pytest.raises(script.ReleaseError, match="does not serve the files built here"):
        script.confirm("1.0.0", {"a.whl": wheel})
    served["digests"]["sha256"] = hashlib.sha256(b"built here").hexdigest()
    respx.get(url).respond(json={"urls": [served]})
    script.confirm("1.0.0", {"a.whl": wheel})


@respx.mock
def test_a_broken_off_release_uploads_only_what_is_missing(script, monkeypatch):
    calls = []
    monkeypatch.setattr(script, "run", lambda *command, **_options: calls.append(command))
    respx.get(f"{script.INDEX_URL}/pypi/{script.PROJECT}/1.0.0/json").respond(
        json={"urls": [{"filename": "a.whl", "digests": {"sha256": "x"}}]}
    )
    script.upload("1.0.0", {"a.whl": Path("dist/a.whl"), "a.tar.gz": Path("dist/a.tar.gz")})
    assert len(calls) == 1
    assert str(Path("dist/a.tar.gz")) in calls[0]
    assert str(Path("dist/a.whl")) not in calls[0]


@respx.mock
@pytest.mark.parametrize("fails", [1, 99])
def test_install_check_is_tried_again_and_says_the_version_is_live(script, monkeypatch, fails):
    """One failed download is tried again; a lasting failure still says that the upload itself worked."""
    tries = []
    clock = iter(range(0, 100_000, 100))  # every look at the clock is 100 seconds later
    monkeypatch.setattr(script.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(script.time, "sleep", lambda _seconds: None)

    def install(*command: str) -> None:
        tries.append(command)
        if len(tries) <= fails:
            raise script.ReleaseError("no connection")

    monkeypatch.setattr(script, "run", install)
    respx.get(f"{script.INDEX_URL}/pypi/{script.PROJECT}/1.0.0/json").respond(json={"urls": []})
    if fails == 1:
        script.confirm("1.0.0", {})
        assert len(tries) == 2
    else:
        with pytest.raises(script.ReleaseError, match="IS live on PyPI"):
            script.confirm("1.0.0", {})
