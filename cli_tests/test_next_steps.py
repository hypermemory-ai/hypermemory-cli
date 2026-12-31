"""After an install: the memory commands need no approval, and the person is told what is left to do."""

# ruff: noqa: F811  (pytest fixtures are imported from setup_env)

from __future__ import annotations

import json

import pytest

from hypermemory_cli.main import app
from hypermemory_cli.setup import cloud, content, doctor, next_steps
from hypermemory_cli.setup.paths import layout

from .conftest import make_runner
from .setup_env import (  # noqa: F401  (fixtures)
    api_mock,
    approve_codex_hooks,
    env,
    real_config_untouched,
)

runner = make_runner()
MEMORY_COMMANDS = ("recall", "overview", "nodes", "store", "update", "relate", "forget", "timeline-write", "org use")


def _setup(*agents: str):
    result = runner.invoke(app, ["setup", *agents])
    assert result.exit_code == 0, result.output
    return result


@pytest.mark.parametrize("command", MEMORY_COMMANDS)
def test_claude_may_run_every_memory_command_as_the_skill_writes_it(command):
    assert f"Bash(hm {command} *)" in content.CLAUDE_ALLOW
    assert f"Bash(hm --json {command} *)" in content.CLAUDE_ALLOW


def test_signing_in_and_settings_still_ask():
    allowed = " ".join(content.CLAUDE_ALLOW) + content.codex_rules()
    for command in ("login", "logout", "config", "setup", "uninstall", "export"):
        assert f"(hm {command}" not in allowed and f"--json {command}" not in allowed and f'"{command}"' not in allowed


def test_codex_gets_the_rules_and_uninstall_takes_them_away(env, api_mock):
    env.codex.mkdir()
    (env.codex / "rules").mkdir()
    own = env.codex / "rules" / "default.rules"
    own.write_text('prefix_rule(pattern = ["git", "add"])\n')
    _setup("codex")
    rules = env.codex / "rules" / "hypermemory.rules"
    assert rules.read_text() == content.codex_rules()
    assert '["hm", "--json", ["recall"' in rules.read_text()
    assert runner.invoke(app, ["uninstall", "codex"]).exit_code == 0
    assert not rules.exists() and own.exists()


def test_doctor_fails_when_codex_would_ask_every_time(env, api_mock):
    env.codex.mkdir()
    _setup("codex")
    path = layout("codex", "user").rules_file
    assert doctor._rules_check("codex", path).status == "pass"
    path.unlink()
    check = doctor._rules_check("codex", path)
    assert check.status == "fail" and "rerun hm setup" in check.detail


def _lines() -> list[str]:
    return next_steps.lines(checked=True)


def test_setup_ends_with_one_sentence_and_only_what_the_person_must_do(env, api_mock):
    env.codex.mkdir()
    cloud.remember(cloud.DONE)
    assert _setup("claude", "codex").stdout.splitlines() == [
        next_steps.CODEX_APPROVE,
        "HyperMemory is set up in Claude Code. Every new conversation has it.",
    ]


def test_nobody_is_told_to_restart_claude(env, api_mock):
    text = _setup("claude").stdout.lower()
    assert "restart" not in text and "quit" not in text


def test_approved_codex_hooks_are_not_asked_for_again(env, api_mock):
    env.codex.mkdir()
    _setup("codex")
    assert _lines() == [next_steps.CODEX_APPROVE, "Then HyperMemory works in every new Codex conversation."]
    approve_codex_hooks(env)
    assert _lines() == ["HyperMemory works in Codex. Every new conversation has it."]


def test_the_installer_ends_with_it_after_its_own_check(env, api_mock, monkeypatch):
    monkeypatch.setenv("HYPERMEMORY_INSTALLER", "1")
    assert _setup("claude").stdout == ""
    result = runner.invoke(app, ["next-steps"])
    assert result.exit_code == 0
    assert result.stdout.splitlines()[-1] == "HyperMemory works in Claude Code. Every new conversation has it."


def test_a_dry_run_and_an_empty_computer_end_without_it(env, api_mock):
    assert "HyperMemory is set up" not in _setup("claude", "--dry-run").stdout
    result = runner.invoke(app, ["next-steps"])
    assert result.exit_code == 0 and result.stdout == ""


def test_an_older_claude_setup_gets_the_missing_permissions(env, api_mock):
    _setup("claude")
    path = env.claude / "settings.json"
    settings = json.loads(path.read_text())
    settings["permissions"]["allow"].remove("Bash(hm --json store *)")
    path.write_text(json.dumps(settings))
    _setup("claude")
    assert "Bash(hm --json store *)" in json.loads(path.read_text())["permissions"]["allow"]


def test_every_codex_hook_says_it_is_from_hypermemory(env, api_mock):
    env.codex.mkdir()
    _setup("codex")
    events = json.loads((env.codex / "hooks.json").read_text())["hooks"]
    names = [handler["statusMessage"] for groups in events.values() for group in groups for handler in group["hooks"]]
    assert len(names) == 3 and all(name.startswith("HyperMemory: ") for name in names)


def test_hooks_of_an_older_setup_get_their_names_and_need_a_new_approval(env, api_mock):
    """Codex drops the approval of a changed hook, so the person must hear about it."""
    env.codex.mkdir()
    _setup("codex")
    path = env.codex / "hooks.json"
    current = path.read_text()
    older = json.loads(current)
    for groups in older["hooks"].values():
        del groups[0]["hooks"][0]["statusMessage"]
    graft = {"hooks": [{"type": "command", "command": "graft"}]}
    older["hooks"]["Stop"].insert(0, graft)
    path.write_text(json.dumps(older))
    approve_codex_hooks(env)
    assert next_steps.CODEX_APPROVE not in _lines()
    output = _setup("codex").stdout
    assert next_steps.CODEX_APPROVE in output
    updated = json.loads(path.read_text())
    assert updated["hooks"]["Stop"].pop(0) == graft  # other tools' hooks stay as they are, in their place
    assert updated == json.loads(current)
