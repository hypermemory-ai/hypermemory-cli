"""HyperMemory's connector on the Claude account is blocked on this computer, and only here."""

# ruff: noqa: F811  (pytest fixtures are imported from setup_env)

from __future__ import annotations

import json
import re

import pytest
from typer.testing import CliRunner

from hypermemory_cli import config
from hypermemory_cli.main import app
from hypermemory_cli.setup import cloud, content, doctor, installer
from hypermemory_cli.setup.paths import layout

from .setup_env import API, api_mock, env, git_init, real_config_untouched  # noqa: F401  (fixtures)
from .test_setup_doctor import _healthy

runner = CliRunner()
OURS = {"serverUrl": f"{API}/mcp"}
OTHERS = [{"serverName": "claude.ai Slack"}, {"serverUrl": "https://mcp.example.test/*"}]


@pytest.fixture(autouse=True)
def on_a_computer(monkeypatch):
    """The tests may themselves run in a cloud session."""
    monkeypatch.delenv("CLAUDE_CODE_REMOTE", raising=False)


def _settings(env) -> dict:
    return json.loads((env.claude / "settings.json").read_text())


def _write(env, settings: dict) -> None:
    env.claude.mkdir(exist_ok=True)
    (env.claude / "settings.json").write_text(json.dumps(settings))


def _install(env, scope: str = "user", cwd=None, **options):
    return installer.install("claude", scope, cwd=cwd or env.tmp, **options)


def _uninstall(env) -> None:
    installer.uninstall("claude", scope=None, cwd=env.tmp)


def _hook(payload: dict | str):
    text = payload if isinstance(payload, str) else json.dumps(payload)
    result = runner.invoke(app, ["hook", "pre-tool-use", "--agent", "claude"], input=text)
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)["hookSpecificOutput"] if result.stdout.strip() else None


def _connector_check(env):
    return next(check for check in doctor.run(env.tmp) if check.name == "claude (user) connector")


# ── The settings entry ───────────────────────────────────────────────────────


def test_setup_blocks_the_connector_and_uninstall_restores_the_settings(env, api_mock):
    before = {"model": "x", "deniedMcpServers": list(OTHERS), "enabledPlugins": {"a@b": True}}
    _write(env, before)
    report = _install(env)
    assert _settings(env)["deniedMcpServers"] == [*OTHERS, OURS]
    assert "disableClaudeAiConnectors" not in _settings(env)
    said = [line for line in report.lines if "HyperMemory's connector" in line]
    assert len(said) == 1 and "on this computer only" in said[0] and "cloud sessions keep it" in said[0]
    _install(env)
    assert _settings(env)["deniedMcpServers"] == [*OTHERS, OURS]
    _uninstall(env)
    assert _settings(env) == before


def test_without_a_list_before_none_is_left_behind(env, api_mock):
    _write(env, {"model": "x"})
    _install(env)
    assert _settings(env)["deniedMcpServers"] == [OURS]
    _uninstall(env)
    assert _settings(env) == {"model": "x"}


def test_an_entry_the_person_had_stays_after_uninstall(env, api_mock):
    _write(env, {"deniedMcpServers": [OURS]})
    _install(env)
    _install(env)
    assert _settings(env)["deniedMcpServers"] == [OURS]
    _uninstall(env)
    assert _settings(env) == {"deniedMcpServers": [OURS]}


def test_another_server_address_replaces_the_entry(env, api_mock, monkeypatch):
    _write(env, {"deniedMcpServers": list(OTHERS)})
    _install(env)
    monkeypatch.setattr(cloud, "connector_url", lambda: "https://other.hm-test.invalid/mcp")
    _install(env)
    assert _settings(env)["deniedMcpServers"] == [*OTHERS, {"serverUrl": "https://other.hm-test.invalid/mcp"}]
    _uninstall(env)
    assert _settings(env) == {"deniedMcpServers": OTHERS}


def test_a_setup_of_an_older_version_gets_the_block(env, api_mock):
    _install(env)
    settings = _settings(env)
    del settings["deniedMcpServers"], settings["hooks"]["PreToolUse"]
    _write(env, settings)
    path = env.hm_dir / "setup-manifest.json"
    recorded = json.loads(path.read_text())
    for entry in recorded["installs"].values():
        del entry["hooks"]["denied"], entry["hooks"]["commands"]["PreToolUse"]
    path.write_text(json.dumps(recorded))
    _install(env)
    assert _settings(env)["deniedMcpServers"] == [OURS] and "PreToolUse" in _settings(env)["hooks"]


def test_a_dry_run_and_no_hooks_change_no_settings(env, api_mock):
    _write(env, {"model": "x"})
    _install(env, dry_run=True)
    _install(env, hooks=False)
    assert _settings(env) == {"model": "x"}


def test_a_project_gets_only_the_hook(env, api_mock):
    """Claude Code does not read the list from a repository's settings."""
    project = git_init(env.tmp / "project")
    report = _install(env, "project", project)
    settings = json.loads((project / ".claude" / "settings.json").read_text())
    assert "deniedMcpServers" not in settings and "PreToolUse" in settings["hooks"]
    assert any("in this repository on your computers" in line for line in report.lines)


def test_a_broken_list_is_named_and_kept(env, api_mock):
    _write(env, {"deniedMcpServers": "all"})
    result = runner.invoke(app, ["setup", "claude"])
    assert result.exit_code == 1 and "deniedMcpServers" in result.stderr
    assert _settings(env) == {"deniedMcpServers": "all"}


# ── The hook ─────────────────────────────────────────────────────────────────


def test_the_tools_are_those_the_cloud_script_knows():
    names = set(re.findall(r"\bhm_[a-z_]+", cloud.script().split("def ", 1)[0].split("RULES", 1)[0]))
    assert set(content.CONNECTOR_TOOLS) == names


@pytest.mark.parametrize("server", ["claude_ai_HyperMemory", "0a1b2c3d-1111-2222-3333-444455556666", "x__y"])
def test_every_connector_tool_is_refused_under_any_name(env, server):
    for tool in content.CONNECTOR_TOOLS:
        answer = _hook({"tool_name": f"mcp__{server}__{tool}"})
        assert answer["permissionDecision"] == "deny" and "hm recall" in answer["permissionDecisionReason"]


@pytest.mark.parametrize(
    "tool", ["Bash", "mcp__github__get_issue", "mcp__other__hm_print", "mcp__x__hm_recall_all", "hm_recall", None, 7]
)
def test_every_other_tool_passes(env, tool):
    assert _hook({"tool_name": tool}) is None


def test_the_hook_fails_open(env):
    assert _hook("") is None and _hook("{broken") is None and _hook("[]") is None


def test_a_cloud_session_keeps_the_connector(env, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_REMOTE", "true")
    assert _hook({"tool_name": "mcp__hypermemory__hm_recall"}) is None


def test_the_hook_starts_only_for_the_connector_tools(env, api_mock):
    _install(env)
    (group,) = _settings(env)["hooks"]["PreToolUse"]
    assert group["matcher"] == content.CONNECTOR_TOOL_PATTERN
    assert group["hooks"][0]["command"] == layout("claude", "user").hook_command("pre-tool-use")
    assert re.search(group["matcher"], "mcp__a__hm_store") and not re.search(group["matcher"], "mcp__a__hm_stores")


def test_the_cloud_script_blocks_nothing():
    assert "deniedMcpServers" not in cloud.script()


# ── Doctor ───────────────────────────────────────────────────────────────────


def test_doctor_shows_the_block_and_its_loss(env, api_mock, monkeypatch):
    _healthy(api_mock)
    _install(env)
    assert config.resolve_api_url() == API
    check = _connector_check(env)
    assert check.status == "pass" and "blocked on this computer" in check.detail
    settings = _settings(env)
    del settings["deniedMcpServers"]
    _write(env, settings)
    check = _connector_check(env)
    assert check.status == "fail" and "rerun hm setup" in check.detail
    monkeypatch.setenv("CLAUDE_CODE_REMOTE", "true")
    assert _connector_check(env).status == "skip"
