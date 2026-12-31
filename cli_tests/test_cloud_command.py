"""`hm cloud setup`: the page it opens, once during an install, and what remembers it."""

# ruff: noqa: F811  (pytest fixtures are imported from setup_env)

from __future__ import annotations

import json
from urllib.parse import parse_qs

import httpx
import pytest

from hypermemory_cli import auth
from hypermemory_cli.commands import cloud as command
from hypermemory_cli.main import app
from hypermemory_cli.setup import cloud, content, doctor, next_steps

from .conftest import make_runner
from .setup_env import API, api_mock, env, real_config_untouched  # noqa: F401  (fixtures)

runner = make_runner()


@pytest.fixture
def desk(env, monkeypatch):
    """A person at a terminal, with a browser that records what it opens. Nobody answers anything."""
    opened: list[str] = []

    def asked(*arguments, **_options):
        raise AssertionError(f"asked: {arguments}")

    for name in ("typer.confirm", "typer.prompt", "builtins.input"):
        monkeypatch.setattr(name, asked)
    monkeypatch.setattr(command, "_person_is_here", lambda: True)
    monkeypatch.setattr(auth, "browser_unavailable", lambda *_: None)
    monkeypatch.setattr(auth, "_open_browser", lambda url: opened.append(url) or True)
    return opened


def _run(*arguments: str):
    result = runner.invoke(app, ["cloud", "setup", *arguments])
    assert result.exit_code == 0, result.output
    return result


def test_print_gives_exactly_the_script_and_touches_nothing(desk):
    assert _run("--print").stdout == cloud.script()
    assert desk == []
    assert cloud.status() is None


def test_it_opens_one_page_with_the_request_filled_in(desk):
    result = _run()
    (link,) = desk
    page, query = link.split("?")
    fields = parse_qs(query, strict_parsing=True)
    assert page == "https://claude.ai/code" and set(fields) == {"environment", "prompt"}
    assert fields["environment"] == ["Default"]
    (request,) = fields["prompt"]
    assert request == cloud.request()
    assert cloud.setup_lines() in request  # exactly the lines, whatever the encoding does
    assert f"{API}/mcp" in request and cloud.CONNECTORS_PAGE in request
    assert len(result.stdout.splitlines()) == 1 and "press Send" in result.stdout
    assert cloud.status() == cloud.OPENED


def test_without_a_browser_it_prints_the_request(desk, monkeypatch):
    monkeypatch.setattr(auth, "browser_unavailable", lambda *_: "no display is available")
    assert cloud.request() in _run().stdout
    assert desk == [] and cloud.status() is None


def test_with_nobody_there_it_prints_it_as_data(env):
    data = json.loads(_run().stdout)
    assert data["connector"] == {"name": "HyperMemory", "url": f"{API}/mcp"}
    assert data["setup_lines"] == cloud.setup_lines() and data["session_link"] == cloud.session_link()
    assert cloud.status() is None


def test_an_install_opens_it_once(desk, api_mock):
    assert _run("--offer").stdout == ""  # HyperMemory is not in Claude here
    runner.invoke(app, ["setup", "claude"])
    assert "press Send" in _run("--offer").stdout
    assert _run("--offer").stdout == ""
    assert len(desk) == 1


@pytest.mark.parametrize("answer", ["done", "skipped"])
def test_an_answer_given_to_an_older_version_still_counts(desk, api_mock, answer):
    """2.3.14 also kept which script it was. An older one keeps working, so nobody is sent back."""
    runner.invoke(app, ["setup", "claude"])
    env_file = cloud._state_file()
    env_file.write_text(json.dumps({"answer": answer, "script": "0" * 64}))
    assert _run("--offer").stdout == "" and desk == []
    assert "cloud" not in "\n".join(next_steps.lines(checked=True))


def test_an_install_with_nobody_there_opens_nothing(env, api_mock, monkeypatch):
    monkeypatch.setattr(auth, "_open_browser", lambda url: pytest.fail(f"opened {url}"))
    runner.invoke(app, ["setup", "claude"])
    assert _run("--offer").stdout == ""
    assert cloud.status() is None


def test_doctor_and_the_end_of_an_install_follow_it(env, api_mock):
    api_mock.get(f"{API}/health").mock(return_value=httpx.Response(200, text="ok"))
    runner.invoke(app, ["setup", "claude"])

    def check() -> doctor.Check:
        return {check.name: check for check in doctor.run(env.tmp)}["claude cloud"]

    assert check().status == "skip" and next_steps.CLOUD in next_steps.lines(checked=True)
    cloud.remember(cloud.OPENED)
    # hm cannot see whether the person pressed Send, so it does not call that a pass.
    assert check().status == "skip" and "press Send" in check().detail
    assert next_steps.CLOUD not in next_steps.lines(checked=True)
    cloud.remember(cloud.DONE)
    assert check().status == "pass"


def test_claude_here_is_told_to_leave_the_connectors_tools_alone():
    assert "do not use the tools of a HyperMemory connector" in content.claude_block()
