"""`hm install --update`: fetches the current installer and hands over to it for the agents already set up."""

# ruff: noqa: F811  (pytest fixtures are imported from setup_env)

from __future__ import annotations

import subprocess
from pathlib import Path

import httpx
import pytest

from hypermemory_cli.main import app
from hypermemory_cli.setup import update

from .conftest import make_runner
from .setup_env import (  # noqa: F401  (fixtures)
    api_mock,
    env,
    real_config_untouched,
)

runner = make_runner()
SCRIPT = (Path(__file__).resolve().parents[1] / "install.sh").read_text()


@pytest.fixture
def handed_over(monkeypatch):
    """What the command would become; the real one replaces this process."""
    calls: list[list[str]] = []
    monkeypatch.setattr(update.os, "execv", lambda _shell, argv: calls.append(argv))
    return calls


@pytest.fixture
def server(api_mock):
    """The address of the installer, answering with the real install.sh."""
    return api_mock.get(update.INSTALLER).mock(return_value=httpx.Response(200, text=SCRIPT))


def test_updates_only_the_agents_that_are_set_up(env, server, handed_over):
    assert runner.invoke(app, ["setup", "codex", "claude"]).exit_code == 0
    result = runner.invoke(app, ["install", "--update"])
    assert result.exit_code == 0, result.output
    (argv,) = handed_over
    assert argv[1:] == ["-c", SCRIPT, "install.sh", "claude", "codex"]  # not Kimi or Hermes, which are there too


def test_without_agents_updates_only_hm(env, server, handed_over):
    assert runner.invoke(app, ["install", "--update"]).exit_code == 0
    assert handed_over[0][3:] == ["install.sh", "--hm-only"]


def test_an_agent_of_one_project_is_not_set_up_everywhere(env, server, handed_over, monkeypatch):
    project = env.tmp / "repo"
    project.mkdir()
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    monkeypatch.chdir(project)
    assert runner.invoke(app, ["setup", "claude", "--scope", "project"]).exit_code == 0
    assert runner.invoke(app, ["install", "--update"]).exit_code == 0
    assert handed_over[0][3:] == ["install.sh", "--hm-only"]


def test_without_the_option_says_what_to_run(env, server, handed_over):
    result = runner.invoke(app, ["install"])
    assert result.exit_code == 2 and "To update it, run" in result.stderr
    assert not handed_over and not server.called


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, text="<html>Sign in to this Wi-Fi</html>"),
        httpx.Response(200, text=SCRIPT[: len(SCRIPT) // 2]),
        httpx.Response(200, text=""),
        httpx.Response(503, text=SCRIPT),
        httpx.ConnectError("no network"),
    ],
)
def test_anything_but_the_installer_is_never_run(env, api_mock, handed_over, answer):
    route = api_mock.get(update.INSTALLER)
    route.mock(side_effect=answer) if isinstance(answer, Exception) else route.mock(return_value=answer)
    result = runner.invoke(app, ["install", "--update"])
    assert result.exit_code == 1 and "Error:" in result.stderr
    assert not handed_over
