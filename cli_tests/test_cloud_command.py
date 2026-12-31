"""`hm cloud setup`: the walk through the Claude account, the offer during an install, and what remembers it."""

# ruff: noqa: F811  (pytest fixtures are imported from setup_env)

from __future__ import annotations

import json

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
    """A person at a terminal, with a browser and a clipboard that record what they get."""
    done: list[tuple[str, str]] = []
    monkeypatch.setattr(command, "_can_ask", lambda: True)
    monkeypatch.setattr(auth, "browser_unavailable", lambda *_: None)
    monkeypatch.setattr(auth, "_open_browser", lambda url: done.append(("open", url)) or True)
    monkeypatch.setattr(cloud, "copy", lambda text: done.append(("copy", text)) or True)
    return done


def _run(*arguments: str, answers: str = ""):
    result = runner.invoke(app, ["cloud", "setup", *arguments], input=answers)
    assert result.exit_code == 0, result.output
    return result


def test_print_gives_exactly_the_script_and_touches_nothing(desk):
    assert _run("--print").stdout == cloud.script()
    assert desk == []
    assert cloud.status() is None


def test_the_connector_comes_first_then_the_script(desk):
    result = _run(answers="\n" * 4)
    assert desk == [
        ("copy", f"{API}/mcp"),
        ("open", cloud.CONNECTORS_PAGE),
        ("copy", cloud.script()),
        ("open", cloud.ENVIRONMENTS_PAGE),
    ]
    assert f"{API}/mcp" in result.stdout and "Name it HyperMemory" in result.stdout
    assert "HYPERMEMORY_HOOKS=off" in result.stdout
    assert cloud.status() == cloud.DONE


def test_without_a_browser_or_clipboard_it_says_what_to_do(desk, monkeypatch):
    monkeypatch.setattr(auth, "browser_unavailable", lambda *_: "no display is available")
    monkeypatch.setattr(cloud, "copy", lambda _: False)
    result = _run(answers="\n" * 4)
    assert "Open this page in your browser" in result.stdout and "hm cloud setup --print" in result.stdout
    assert "clipboard" not in result.stdout


def test_with_nobody_there_it_prints_what_to_enter(env):
    data = json.loads(_run().stdout)
    assert data["connector"] == {"name": "HyperMemory", "url": f"{API}/mcp"}
    assert data["setup_script"] == cloud.script()
    assert cloud.status() is None


def test_the_offer_comes_once(desk, api_mock):
    assert _run("--offer").stdout == ""  # HyperMemory is not in Claude here
    assert runner.invoke(app, ["setup", "claude"]).exit_code == 0
    assert "Skipped" in _run("--offer", answers="n\n").stdout
    assert desk == []
    assert _run("--offer").stdout == ""
    assert cloud.status() == cloud.SKIPPED


def test_stopping_halfway_counts_as_skipped(desk, api_mock):
    runner.invoke(app, ["setup", "claude"])
    assert "Skipped" in _run("--offer", answers="y\n\n").stdout  # the input ends at the second page
    assert cloud.status() == cloud.SKIPPED


def test_a_changed_script_is_offered_again(desk, api_mock, monkeypatch):
    runner.invoke(app, ["setup", "claude"])
    _run("--offer", answers="\n" * 5)
    assert cloud.status() == cloud.DONE
    monkeypatch.setattr(cloud, "script", lambda: "newer")
    assert "has changed" in _run("--offer", answers="n\n").stdout


def test_nobody_is_asked_without_a_terminal(env, api_mock):
    runner.invoke(app, ["setup", "claude"])
    assert _run("--offer").stdout == ""
    assert cloud.status() is None


def test_doctor_and_the_next_steps_follow_it(env, api_mock, monkeypatch):
    api_mock.get(f"{API}/health").mock(return_value=httpx.Response(200, text="ok"))
    runner.invoke(app, ["setup", "claude"])

    def check() -> str:
        return {check.name: check.status for check in doctor.run(env.tmp)}["claude cloud"]

    assert check() == "skip" and "hm cloud setup" in "\n".join(next_steps.lines())
    cloud.remember(cloud.DONE)
    assert check() == "pass" and "hm cloud setup" not in "\n".join(next_steps.lines())
    monkeypatch.setattr(cloud, "script", lambda: "newer")
    assert check() == "warn" and "hm cloud setup" in "\n".join(next_steps.lines())


def test_forgetting_says_whether_it_was_set_up(env):
    assert cloud.forget() is False
    cloud.remember(cloud.DONE)
    assert cloud.forget() is True and cloud.status() is None


def test_copy_uses_the_first_program_that_works(env, monkeypatch):
    monkeypatch.setattr(cloud.sys, "platform", "linux")
    folder = env.tmp / "bin"
    monkeypatch.setenv("PATH", f"{folder}:/usr/bin:/bin")
    assert cloud.copy("x") is False
    (folder / "wl-copy").write_text("#!/bin/sh\nexit 1\n")
    (folder / "xclip").write_text(f'#!/bin/sh\ncat > "{env.tmp}/clipboard"\n')
    for name in ("wl-copy", "xclip"):
        (folder / name).chmod(0o755)
    assert cloud.copy("héllo") is True
    assert (env.tmp / "clipboard").read_text(encoding="utf-8") == "héllo"


def test_claude_here_is_told_to_leave_the_connectors_tools_alone():
    assert "do not use the tools of a HyperMemory connector" in content.claude_block()
