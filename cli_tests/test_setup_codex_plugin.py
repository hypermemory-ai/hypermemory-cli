"""`hm setup codex` and `hm uninstall` when the HyperMemory plugin or MCP connector is in Codex."""

# ruff: noqa: F811  (pytest fixtures are imported from setup_env)

from __future__ import annotations

from pathlib import Path

import pytest

from hypermemory_cli.commands import setup as setup_command
from hypermemory_cli.main import app
from hypermemory_cli.setup import codex_plugin, doctor

from .conftest import make_runner
from .setup_env import (  # noqa: F401  (fixtures)
    api_mock,
    env,
    real_config_untouched,
)

runner = make_runner()

PLUGIN = '[plugins."hypermemory@hypermemory-ai"]\nenabled = true\n'
CONNECTOR = '[mcp_servers.memory]\nurl = "https://api.hypermemory.io/mcp"\n'
OTHERS = (
    'model = "gpt"\n\n[plugins."hypercolab@hypermemory-ai"]\nenabled = true\n\n[mcp_servers.graft]\ncommand = "graft"\n'
)
REMOVALS = ["plugin remove hypermemory@hypermemory-ai", "mcp remove memory"]


def _codex(env, *, removes: bool = True, exit_code: int = 0) -> None:
    """Codex with our plugin, its data and a connector next to other ones, and a `codex` that logs its calls."""
    env.codex.mkdir(exist_ok=True)
    (env.codex / "config.toml").write_text(f"{OTHERS}\n{PLUGIN}\n{CONNECTOR}")
    (env.codex / "plugins" / "data" / "hypermemory-hypermemory-ai" / "jobs").mkdir(parents=True, exist_ok=True)
    (env.codex / "plugins" / "data" / "hypercolab-hypermemory-ai").mkdir(exist_ok=True)
    # What is left of the file after each removal, as the real command leaves it.
    (env.tmp / "after-plugin").write_text(f"{OTHERS}\n{CONNECTOR}")
    (env.tmp / "after-mcp").write_text(OTHERS)
    write = f'cp "{env.tmp}/after-$1" "{env.codex}/config.toml"\n' if removes else ""
    (env.tmp / "bin" / "codex").write_text(f'#!/bin/sh\necho "$*" >> "{env.argv_log}"\n{write}exit {exit_code}\n')


def _calls(env) -> list[str]:
    """What hm asked Codex to change; `app-server` only asks which hooks are approved."""
    calls = env.argv_log.read_text().splitlines() if env.argv_log.exists() else []
    return [call for call in calls if call != "app-server"]


def _run(monkeypatch, answer: str | None, *arguments: str):
    """Run hm with this typed answer; None when nobody is at a terminal."""
    monkeypatch.setattr(setup_command, "_can_ask", lambda: answer is not None)
    return runner.invoke(app, list(arguments), input=answer)


def _cli_installed(env) -> bool:
    return (env.codex / "skills" / "hypermemory-cli" / "SKILL.md").exists()


def _data(env) -> list[str]:
    return sorted(path.name for path in (env.codex / "plugins" / "data").iterdir())


def test_yes_installs_the_cli_and_removes_everything_of_the_plugin(env, api_mock, monkeypatch):
    _codex(env)
    result = _run(monkeypatch, "y\n", "setup", "codex")
    assert result.exit_code == 0, result.output
    question = "completely remove the HyperMemory plugin and MCP connector from Codex and install the CLI?"
    assert question in result.output
    assert _calls(env) == REMOVALS
    assert (env.codex / "config.toml").read_text() == OTHERS
    assert _data(env) == ["hypercolab-hypermemory-ai"]  # another plugin's data is not ours
    assert _cli_installed(env)


def test_no_changes_nothing(env, api_mock, monkeypatch):
    _codex(env)
    before = (env.codex / "config.toml").read_text()
    result = _run(monkeypatch, "n\n", "setup", "codex")
    assert result.exit_code == 0, result.output
    assert (env.codex / "config.toml").read_text() == before and len(_data(env)) == 2
    assert not _cli_installed(env) and _calls(env) == []


def test_nobody_to_ask_changes_nothing(env, api_mock, monkeypatch):
    _codex(env)
    result = _run(monkeypatch, None, "setup", "codex")
    assert result.exit_code == 1
    assert not _cli_installed(env) and _calls(env) == []


def test_dry_run_only_says_what_it_would_ask(env, api_mock, monkeypatch):
    _codex(env)
    result = _run(monkeypatch, None, "setup", "codex", "--dry-run")
    assert result.exit_code == 0, result.output
    assert "would ask:" in result.output and _calls(env) == []


def test_other_plugins_and_servers_are_not_asked_about(env, api_mock, monkeypatch):
    _codex(env)
    (env.codex / "config.toml").write_text(OTHERS)
    result = _run(monkeypatch, None, "setup", "codex")
    assert result.exit_code == 0, result.output
    assert "Do you want" not in result.output and _cli_installed(env)


@pytest.mark.parametrize("codex", [{"removes": False}, {"removes": False, "exit_code": 1}])
def test_a_plugin_that_stays_is_reported(env, api_mock, monkeypatch, codex):
    """Codex reports success for a removal that changed nothing, so the file decides."""
    _codex(env, **codex)
    result = _run(monkeypatch, "y\n", "setup", "codex")
    assert result.exit_code == 1
    assert "recalled and saved twice" in " ".join(result.output.split())


def test_codex_is_found_inside_the_chatgpt_app(env, monkeypatch):
    (env.tmp / "bin" / "codex").unlink()
    inside = env.home / "Applications" / codex_plugin._IN_APP
    inside.parent.mkdir(parents=True)
    inside.write_text("#!/bin/sh\n")
    inside.chmod(0o755)
    real_access = codex_plugin.os.access
    # The developer's own ChatGPT app must not count.
    monkeypatch.setattr(
        codex_plugin.os,
        "access",
        lambda path, mode: not str(path).startswith("/Applications") and real_access(path, mode),
    )
    assert codex_plugin._program() == str(inside)


def test_without_codex_to_remove_it_nothing_is_changed(env, api_mock, monkeypatch):
    _codex(env)
    (env.tmp / "bin" / "codex").unlink()
    monkeypatch.setattr(codex_plugin, "_IN_APP", "Nowhere.app/codex")
    result = _run(monkeypatch, "y\n", "setup", "codex")
    assert result.exit_code == 1 and "was not found" in " ".join(result.output.split())
    assert not _cli_installed(env)


def test_a_project_that_sets_it_up_is_named(env):
    project = env.tmp / "project"
    (project / ".codex").mkdir(parents=True)
    (project / ".codex" / "config.toml").write_text(PLUGIN + CONNECTOR)
    findings = codex_plugin.find("user", project / ".codex")
    assert findings.existing == []
    assert "(hypermemory@hypermemory-ai, memory)" in findings.notes[0]


def test_doctor_warns_when_both_are_there(env, api_mock, monkeypatch):
    env.codex.mkdir()
    assert _run(monkeypatch, None, "setup", "codex").exit_code == 0
    _codex(env)
    entry = {"agent": "codex", "scope": "user", "base": str(env.codex)}
    check = doctor._replaced_check("codex", entry)
    assert check.status == "warn" and "in Codex twice" in check.detail


def test_uninstall_asks_about_the_plugin_too(env, removals, monkeypatch):
    _codex(env)
    result = _run(monkeypatch, "y\n", "uninstall")
    assert result.exit_code == 0, result.output
    assert "from Codex too?" in result.output and "https://chatgpt.com/plugins" in result.output
    assert _calls(env) == REMOVALS and _data(env) == ["hypercolab-hypermemory-ai"]
    assert len(removals) == 1


@pytest.mark.parametrize("answer", ["n\n", None])
def test_uninstall_leaves_the_plugin_unless_told(env, removals, monkeypatch, answer):
    _codex(env)
    result = _run(monkeypatch, answer, "uninstall")
    assert result.exit_code == 0, result.output
    assert _calls(env) == [] and len(_data(env)) == 2 and len(removals) == 1


def test_uninstall_keeps_hm_when_the_plugin_stays(env, removals, monkeypatch):
    _codex(env, removes=False)
    result = _run(monkeypatch, "y\n", "uninstall")
    assert result.exit_code == 1 and not removals
    assert "hm is still installed" in result.output


def test_uninstall_takes_out_everything_setup_put_into_codex(env, api_mock, removals, monkeypatch):
    env.codex.mkdir()
    (env.codex / "AGENTS.md").write_text("My own rules.\n")
    (env.codex / "config.toml").write_text(OTHERS)
    assert _run(monkeypatch, None, "setup", "codex").exit_code == 0
    assert _cli_installed(env)
    assert _run(monkeypatch, None, "uninstall").exit_code == 0
    left = {str(path.relative_to(env.codex)) for path in Path(env.codex).rglob("*") if path.is_file()}
    assert left == {"AGENTS.md", "config.toml"}
    assert (env.codex / "AGENTS.md").read_text() == "My own rules.\n"
