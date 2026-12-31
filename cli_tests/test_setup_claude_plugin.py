"""`hm setup claude` when the HyperMemory plugin or MCP connector is already in Claude."""

# ruff: noqa: F811  (pytest fixtures are imported from setup_env)

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from hypermemory_cli.commands import setup as setup_command
from hypermemory_cli.main import app
from hypermemory_cli.setup import claude_plugin, doctor, fileops

from .setup_env import (  # noqa: F401  (fixtures)
    API,
    api_mock,
    env,
    git_init,
    real_config_untouched,
)

runner = CliRunner()

PLUGIN = "hypermemory@hypermemory-plugins"
MCP = {"type": "http", "url": "https://api.hypermemory.io/mcp"}
OLD_TEXT = (
    "# HyperMemory — mandatory, every turn, no exceptions\n\nCall `hm_recall` first.\n\n## Memory-writer dispatch\n\n"
    "Dispatch the agent. Never wait for, poll, or inspect the writer."
)


def _claude(env, plugins: list[dict], *, refuses: str = "") -> None:
    """A `claude` that lists these plugins, logs every call with its folder, and fails calls matching `refuses`."""
    (env.tmp / "plugins.json").write_text(json.dumps(plugins))
    refusal = f'case "$*" in {refuses}) echo "not allowed" >&2; exit 1;; esac\n' if refuses else ""
    (env.tmp / "bin" / "claude").write_text(
        f'#!/bin/sh\ncase "$*" in "plugin list --json") cat "{env.tmp}/plugins.json"; exit 0;; esac\n'
        f'echo "$(pwd -P): $*" >> "{env.argv_log}"\n{refusal}exit 0\n'
    )


def _calls(env) -> list[str]:
    return env.argv_log.read_text().splitlines() if env.argv_log.exists() else []


def _state(env, data: dict) -> None:
    env.claude.mkdir(exist_ok=True)
    (env.claude / ".claude.json").write_text(json.dumps(data))


def _setup(monkeypatch, answer: str | None, *arguments: str):
    """Run setup with this typed answer; None when nobody is at a terminal."""
    monkeypatch.setattr(setup_command, "_can_ask", lambda: answer is not None)
    return runner.invoke(app, ["setup", *(arguments or ("claude",))], input=answer)


def _cli_installed(env) -> bool:
    return (env.claude / "skills" / "hypermemory-cli" / "SKILL.md").exists()


def test_without_the_plugin_nothing_is_asked(env, api_mock, monkeypatch):
    _claude(env, [{"id": "other@market", "scope": "user", "enabled": True}])
    _state(env, {"mcpServers": {"github": {"url": "https://mcp.github.test/mcp"}}})
    result = _setup(monkeypatch, None)
    assert result.exit_code == 0, result.output
    assert "Do you want" not in result.output and _cli_installed(env) and _calls(env) == []


def test_yes_installs_the_cli_and_removes_the_plugin_and_connector(env, api_mock, monkeypatch):
    project = git_init(env.tmp / "project")
    _claude(
        env,
        [
            {"id": PLUGIN, "scope": "user", "enabled": True},
            {"id": PLUGIN, "scope": "project", "enabled": False, "projectPath": str(project)},
            {"id": PLUGIN, "scope": "local", "enabled": True, "projectPath": str(env.tmp / "deleted")},
        ],
    )
    bridge = {"command": "npx", "args": ["mcp-remote", "https://stage.hypermemory.io/mcp"]}
    _state(env, {"mcpServers": {"memory": MCP}, "projects": {str(project): {"mcpServers": {"bridge": bridge}}}})
    (project / ".mcp.json").write_text(json.dumps({"mcpServers": {"shared": MCP}}))
    result = _setup(monkeypatch, "y\n")
    assert result.exit_code == 0, result.output
    question = (
        "Do you want to completely remove the HyperMemory plugin and MCP connector from Claude and install the CLI?"
    )
    assert question in result.output
    assert _cli_installed(env)
    home = env.home.resolve()
    assert _calls(env) == [
        f"{home}: plugin uninstall {PLUGIN} --scope user",
        f"{project}: plugin uninstall {PLUGIN} --scope project",
        f"{home}: mcp remove memory --scope user",
        f"{project}: mcp remove bridge --scope local",
        f"{project}: mcp remove shared --scope project",
    ]


def test_no_changes_nothing(env, api_mock, monkeypatch):
    _claude(env, [{"id": PLUGIN, "scope": "user", "enabled": True}])
    result = _setup(monkeypatch, "n\n")
    assert result.exit_code == 0, result.output
    assert "Nothing was changed" in result.output
    assert not env.claude.exists() and _calls(env) == []


def test_only_an_explicit_answer_counts(env, api_mock, monkeypatch):
    _claude(env, [{"id": PLUGIN, "scope": "user", "enabled": True}])
    result = _setup(monkeypatch, "\n\nn\n")  # Enter alone asks again
    assert result.output.count("Do you want to completely remove") == 3
    assert _calls(env) == []
    assert _setup(monkeypatch, "").exit_code == 1  # the terminal went away
    assert not env.claude.exists() and _calls(env) == []


def test_with_nobody_to_ask_it_stops_and_other_agents_go_on(env, api_mock, monkeypatch):
    _claude(env, [{"id": PLUGIN, "scope": "user", "enabled": True}])
    result = _setup(monkeypatch, None, "claude", "codex")
    assert result.exit_code == 1
    assert "Run `hm setup claude` in a terminal" in result.stderr
    assert not env.claude.exists() and _calls(env) == []
    assert (env.codex / "hooks.json").exists()


def test_dry_run_shows_the_question_and_removes_nothing(env, api_mock, monkeypatch):
    _claude(env, [{"id": PLUGIN, "scope": "user", "enabled": True}])
    result = _setup(monkeypatch, None, "claude", "--dry-run")
    assert result.exit_code == 0, result.output
    assert "would ask: Do you want to completely remove the HyperMemory plugin from Claude" in result.output
    assert not env.claude.exists() and _calls(env) == []


def test_a_failed_install_keeps_the_plugin(env, api_mock, monkeypatch):
    _claude(env, [{"id": PLUGIN, "scope": "user", "enabled": True}])
    (env.claude / "skills" / "hypermemory-cli").mkdir(parents=True)
    (env.claude / "skills" / "hypermemory-cli" / "SKILL.md").write_text("somebody else's\n")
    result = _setup(monkeypatch, "y\n")
    assert result.exit_code == 1 and "already exists" in result.stderr
    assert _calls(env) == []


def test_what_cannot_be_removed_is_named_and_the_rest_goes(env, api_mock, monkeypatch):
    _claude(env, [{"id": PLUGIN, "scope": "user", "enabled": True}], refuses='"plugin uninstall "*')
    _state(env, {"mcpServers": {"memory": MCP}})
    result = _setup(monkeypatch, "y\n")
    assert result.exit_code == 1
    assert "still there" in result.stderr and "not allowed" in result.stderr
    assert "removed MCP connector memory" in result.output


def test_the_account_plugin_is_turned_off_here_and_then_left_alone(env, api_mock, monkeypatch):
    _claude(env, [{"id": "hypermemory@synced", "scope": "synced", "enabled": True}])
    result = _setup(monkeypatch, "y\n")
    assert result.exit_code == 0, result.output
    assert _calls(env) == [f"{env.home.resolve()}: plugin disable hypermemory@synced --scope user"]
    assert claude_plugin.ACCOUNT_PLUGINS in result.output
    _claude(env, [{"id": "hypermemory@synced", "scope": "synced", "enabled": False}])
    assert "Do you want" not in _setup(monkeypatch, None).output


def test_old_plugin_instructions_go_and_the_persons_text_stays(env, api_mock, monkeypatch):
    project, only = git_init(env.tmp / "project"), git_init(env.tmp / "only")
    _claude(env, [])
    _state(env, {"projects": {str(project / "src"): {}, str(only): {}}})
    (project / "src").mkdir()
    (env.claude / "CLAUDE.md").write_text(f"# Mine\n\n{OLD_TEXT}\n\n# Also mine\n")
    (project / "CLAUDE.md").write_text(f"# Project\n\n{OLD_TEXT}\n")
    (only / "CLAUDE.md").write_text(f"{OLD_TEXT}\n")
    helper = env.claude / "hypermemory" / "hm_skills.py"
    helper.parent.mkdir()
    helper.write_text("")
    result = _setup(monkeypatch, "y\n")
    assert result.exit_code == 0, result.output
    assert "what is left of the HyperMemory plugin" in result.output
    mine = (env.claude / "CLAUDE.md").read_text()
    assert mine.startswith("# Mine\n\n# Also mine\n") and fileops.has_block(mine) and "no exceptions" not in mine
    assert (project / "CLAUDE.md").read_text() == "# Project\n"
    assert not (only / "CLAUDE.md").exists() and not helper.exists()


def test_project_scope_looks_at_this_project_only(env, api_mock, monkeypatch):
    project, other = git_init(env.tmp / "project"), git_init(env.tmp / "other")
    _claude(env, [{"id": PLUGIN, "scope": "project", "enabled": True, "projectPath": str(other)}])
    _state(env, {"projects": {str(other): {"mcpServers": {"memory": MCP}}}})
    monkeypatch.chdir(project)
    assert "Do you want" not in _setup(monkeypatch, None, "claude", "--scope", "project").output
    (project / ".mcp.json").write_text(json.dumps({"mcpServers": {"shared": MCP}}))
    findings = claude_plugin.find("project", project)
    assert [(item.name, item.scope) for item in findings.existing] == [("shared", "project")]


def test_what_could_not_be_checked_is_said(env, api_mock, monkeypatch):
    project = git_init(env.tmp / "project")
    (project / ".mcp.json").write_text("{broken")
    (project / "CLAUDE.md").write_bytes(b"\xff\xfe")
    _state(env, {"projects": {str(project): {}}, "claudeAiMcpEverConnected": ["claude.ai HyperMemory"]})
    (env.claude / "scheduled-tasks" / claude_plugin.NIGHTLY_TASK).mkdir(parents=True)
    (env.tmp / "bin" / "claude").unlink()
    result = _setup(monkeypatch, None)
    assert result.exit_code == 0, result.output
    for expected in (
        "not on your PATH",
        ".mcp.json",
        "CLAUDE.md",
        claude_plugin.ACCOUNT_CONNECTORS,
        "On this computer `hm setup` blocks it",
        "scheduled the task",
    ):
        assert expected in result.output


def test_an_unreadable_plugin_list_stops_setup(env, api_mock, monkeypatch):
    _claude(env, [])
    (env.tmp / "plugins.json").write_text("No plugins installed")
    result = _setup(monkeypatch, None)
    assert result.exit_code == 1 and "update Claude Code" in result.stderr
    assert not env.claude.exists()


@pytest.mark.parametrize(
    ("server", "ours"),
    [
        (MCP, True),
        ({"url": "https://hypermemory.io/mcp/"}, True),
        ({"url": "https://stage.hypermemory.io/colab/mcp"}, False),
        ({"url": "https://nothypermemory.io/mcp"}, False),
        ({"url": "https://example.test/mcp?for=hypermemory.io"}, False),
        ({"command": "hypermemory"}, False),
        ("broken", False),
    ],
)
def test_only_the_hypermemory_server_counts(server, ours):
    assert claude_plugin.is_ours(server) is ours


def test_doctor_reports_both(env, api_mock, monkeypatch):
    api_mock.get(f"{API}/health").mock(return_value=httpx.Response(200, text="ok"))
    _claude(env, [])
    assert _setup(monkeypatch, None).exit_code == 0

    def plugin_check() -> doctor.Check:
        return {check.name: check for check in doctor.run(Path(env.tmp))}["claude (user) plugin"]

    assert plugin_check().status == "pass"
    _claude(env, [{"id": PLUGIN, "scope": "user", "enabled": True}])
    assert plugin_check().status == "warn" and PLUGIN in plugin_check().detail
