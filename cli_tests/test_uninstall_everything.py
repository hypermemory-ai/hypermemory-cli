"""`hm uninstall`: one command removes the agents' setup, the sign-in and hm itself, in that order."""

# ruff: noqa: F811  (pytest fixtures are imported from setup_env)

from __future__ import annotations

import json

import pytest

from hypermemory_cli import config
from hypermemory_cli.main import app
from hypermemory_cli.setup import cloud, manifest, program
from hypermemory_cli.setup.paths import SetupError

from .conftest import make_runner
from .setup_env import (  # noqa: F401  (fixtures)
    api_mock,
    env,
    real_config_untouched,
)

runner = make_runner()
# The real function; the `removals` fixture replaces it in the module for every test.
real_remove = program.remove


@pytest.fixture
def signed_in(env, api_mock, memory_keyring):
    """Claude and Kimi set up, a stored sign-in, caches, and a project binding the plugins share."""
    config.save_config(api_key="hm_stored", access_token="at", refresh_token="rt", client_id="c1")
    assert runner.invoke(app, ["setup", "claude", "kimi"]).exit_code == 0
    (env.hm_dir / "hook-state" / "claude").mkdir(parents=True)
    (env.hm_dir / "projects.json").write_text("{}")
    env.keyring = memory_keyring
    return env


@pytest.mark.parametrize("argv", [["uninstall"], ["uninstall", "all"]])
def test_one_command_removes_everything(signed_in, removals, argv):
    result = runner.invoke(app, argv)
    assert result.exit_code == 0, result.output
    assert not manifest.manifest_path().exists()
    assert not (signed_in.claude / "settings.json").exists() and not (signed_in.kimi / "config.toml").exists()
    assert signed_in.keyring.store == {}
    # Only the file the plugins use as well is left.
    assert [path.name for path in signed_in.hm_dir.iterdir()] == ["projects.json"]
    assert len(removals) == 1
    assert "HyperMemory is uninstalled." in result.stdout


def test_that_claudes_cloud_is_set_up_outlives_an_uninstall(signed_in, removals):
    """It is still set up there, so an install after this one must not open its page again."""
    cloud.remember(cloud.DONE)
    result = runner.invoke(app, ["uninstall"])
    assert result.exit_code == 0, result.output
    assert cloud.status() == cloud.DONE and cloud.CONNECTORS_PAGE in result.stdout


def test_works_when_the_agents_are_already_clean(env, removals):
    result = runner.invoke(app, ["uninstall"])
    assert result.exit_code == 0, result.output
    assert "No agent is recorded" in result.stdout and len(removals) == 1


def test_dry_run_removes_nothing(signed_in, removals):
    result = runner.invoke(app, ["uninstall", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "would run: python -m pip uninstall --yes hypermemory-cli" in result.stdout
    assert manifest.manifest_path().exists() and signed_in.keyring.store and not removals


@pytest.mark.parametrize(
    "argv", [["uninstall", "claude"], ["uninstall", "--keep-hm"], ["uninstall", "--scope", "user"]]
)
def test_asking_for_less_keeps_hm_and_the_sign_in(signed_in, removals, argv):
    result = runner.invoke(app, argv)
    assert result.exit_code == 0, result.output
    assert not (signed_in.claude / "settings.json").exists()
    assert signed_in.keyring.store and not removals


def test_hm_stays_while_an_agent_still_needs_it(signed_in, removals):
    data = manifest.load()
    data["installs"]["cursor:user:/x"] = {"agent": "cursor", "scope": "user", "base": "/x", "files": {}, "dirs": []}
    manifest.manifest_path().write_text(json.dumps(data))
    result = runner.invoke(app, ["uninstall"])
    assert result.exit_code == 1
    assert "hm is still installed" in result.stderr
    assert signed_in.keyring.store and not removals


def test_a_failed_removal_says_hm_is_still_there(env, monkeypatch):
    def refuse(_):
        raise SetupError("`uv tool uninstall hypermemory-cli` did not work: disk is read-only")

    monkeypatch.setattr(program, "remove", refuse)
    result = runner.invoke(app, ["uninstall"])
    assert result.exit_code == 1
    assert "hm is not completely removed" in result.stderr and "read-only" in result.stderr
    assert "HyperMemory is uninstalled" not in result.stdout


def test_a_locked_keyring_is_reported(signed_in, removals, monkeypatch):
    monkeypatch.setattr("hypermemory_cli.credentials.set_secrets", lambda _values: False)
    result = runner.invoke(app, ["uninstall"])
    assert result.exit_code == 1 and "keyring" in result.stderr
    assert config.CONFIG_FILE.exists() and not removals


def test_another_copy_that_stays_is_named_before_hm_goes(env, monkeypatch, capsys):
    """Once hm is gone it cannot load anything more, so everything that can go wrong is said before."""
    said_before = []
    monkeypatch.setattr(program, "remove_others", lambda _search: ([], ["/old/hm: managed by the system"]))
    monkeypatch.setattr(program, "remove", lambda _removal: said_before.append(capsys.readouterr().err))
    with pytest.raises(SystemExit) as stopped:
        app(["uninstall"])
    assert stopped.value.code == 1
    assert "/old/hm: managed by the system" in said_before[0]
    assert "except for the other copy" in capsys.readouterr().err


# ── which tool removes hm ────────────────────────────────────────────────────


@pytest.fixture
def copy(env):
    """An installed hm, with uv and pipx on PATH."""
    for name in ("uv", "pipx"):
        tool = env.tmp / "bin" / name
        tool.write_text("#!/bin/sh\n")
        tool.chmod(0o755)
    prefix = env.tmp / "tools" / "venvs" / "hypermemory-cli"
    prefix.mkdir(parents=True)
    return program.Copy("/x/python", "2.3.5", prefix, editable=False, pip=True)


def test_uv_removes_what_uv_installed(copy):
    (copy.prefix / "uv-receipt.toml").touch()
    removal = program.how_to_remove(copy)
    assert str(removal) == "uv tool uninstall hypermemory-cli"
    assert removal.env == {"UV_TOOL_DIR": str(copy.prefix.parent)}


def test_pipx_removes_what_pipx_installed(copy):
    (copy.prefix / "pipx_metadata.json").touch()
    removal = program.how_to_remove(copy)
    assert str(removal) == "pipx uninstall hypermemory-cli"
    assert removal.env == {"PIPX_HOME": str(copy.prefix.parent.parent)}


def test_pip_removes_the_rest(copy):
    assert program.how_to_remove(copy).command == ["/x/python", "-m", "pip", "uninstall", "--yes", "hypermemory-cli"]
    copy.pip = False
    assert program.how_to_remove(copy).command[1:] == ["pip", "uninstall", "--python", "/x/python", "hypermemory-cli"]


def test_a_source_checkout_is_left_alone(copy):
    copy.editable = True
    with pytest.raises(SetupError, match="source code"):
        program.how_to_remove(copy)


def test_remove_reports_what_the_tool_said(env):
    real_remove(program.Removal(["sh", "-c", 'test "$UV_TOOL_DIR" = /tools'], {"UV_TOOL_DIR": "/tools"}))
    with pytest.raises(SetupError, match="no such tool"):
        real_remove(program.Removal(["sh", "-c", "echo no such tool >&2; exit 2"]))
