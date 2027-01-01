"""`hm setup` / `hm uninstall` with several targets, `all` detection, skip lines and partial failure."""

# ruff: noqa: F811  (pytest fixtures are imported from setup_env)

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hypermemory_cli.main import app
from hypermemory_cli.setup import AGENTS, HOOK_AGENTS, agents, manifest
from hypermemory_cli.tasks import LINE

from .hermes_env import install_fake_hermes
from .setup_env import (  # noqa: F401  (fixtures)
    api_mock,
    env,
    git_init,
    real_config_untouched,
)

runner = CliRunner()


def _snapshot(*roots: Path) -> dict[str, bytes]:
    files = [path for root in roots if root.exists() for path in sorted(root.rglob("*")) if path.is_file()]
    return {str(path): path.read_bytes() for path in files}


def _fake_binary(env, name: str) -> None:
    script = env.tmp / "bin" / name
    script.write_text("#!/bin/sh\nexit 0\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)


def _summary(stdout: str) -> dict[str, str]:
    """agent -> status from the summary table near the end of the output; what the person must do comes after it."""
    lines = stdout.split("\nSummary\n", 1)[1].split("\n== ")[0].split(LINE)[0].splitlines()
    return {line.split()[0]: line.split()[1] for line in lines if line.startswith("  ")}


@pytest.fixture
def machine(env, api_mock, monkeypatch):
    """Claude, Kimi and OpenClaw found by their home dirs, Hermes by its (fake) binary; Codex absent."""
    for fake in ("claude", "codex"):
        (env.tmp / "bin" / fake).unlink()
    env.claude.mkdir()
    env.kimi.mkdir()
    env.openclaw.mkdir()
    env.hermes_fake = install_fake_hermes(env, monkeypatch)
    return env


# ── detection ────────────────────────────────────────────────────────────────


def test_registry_lists_every_agent_once():
    assert AGENTS == ("claude", "codex", "hermes", "kimi", "openclaw")
    assert HOOK_AGENTS == ("claude", "codex", "kimi")
    assert agents.get("hermes").scopes == ("user",)
    assert agents.get("openclaw").scopes == ("user", "project")


@pytest.mark.parametrize(
    ("name", "home_attr"),
    [("claude", "claude"), ("codex", "codex"), ("hermes", "hermes"), ("kimi", "kimi"), ("openclaw", "openclaw")],
)
def test_detection_by_binary_or_home(env, name, home_attr):
    spec = agents.get(name)
    for fake in ("claude", "codex"):
        (env.tmp / "bin" / fake).unlink(missing_ok=True)
    assert spec.home() == getattr(env, home_attr)
    assert spec.detect() is None
    assert spec.not_detected() == f"not detected: no `{name}` on PATH and no {getattr(env, home_attr)}"
    getattr(env, home_attr).mkdir()
    assert spec.detect() == f"{getattr(env, home_attr)} exists"
    getattr(env, home_attr).rmdir()
    _fake_binary(env, name)
    assert spec.detect() == f"`{name}` on PATH ({env.tmp / 'bin' / name})"


def test_detection_follows_the_home_variables(env, monkeypatch):
    (env.tmp / "bin" / "codex").unlink()
    custom = env.tmp / "elsewhere" / "codex-home"
    custom.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(custom))
    assert agents.get("codex").detect() == f"{custom} exists"


# ── hm setup all ─────────────────────────────────────────────────────────────


def test_setup_all_dry_run_sets_up_detected_agents_and_skips_codex(machine):
    result = runner.invoke(app, ["setup", "all", "--dry-run"])
    assert result.exit_code == 0, result.output
    out = result.stdout
    for name in ("claude", "hermes", "kimi", "openclaw"):
        assert f"== {name} (user scope) [dry run]" in out, name
    assert f"== codex: skipped (not detected: no `codex` on PATH and no {machine.codex})" in out
    assert f"detected: {machine.claude} exists" in out
    assert "detected: `hermes` on PATH" in out
    assert _summary(out) == {"claude": "ok", "codex": "skipped", "hermes": "ok", "kimi": "ok", "openclaw": "ok"}
    assert out.index("== claude") < out.index("== codex") < out.index("== hermes") < out.index("== kimi")
    assert not manifest.manifest_path().exists()
    assert not (machine.claude / "settings.json").exists()


def test_setup_all_and_uninstall_all_round_trip(machine):
    before = _snapshot(machine.home, machine.hermes_fake.home)
    result = runner.invoke(app, ["setup", "all", "--verbose"])
    assert result.exit_code == 0, result.output
    assert _summary(result.stdout) == {
        "claude": "ok",
        "codex": "skipped",
        "hermes": "ok",
        "kimi": "ok",
        "openclaw": "ok",
    }
    assert "HyperMemory is set up in Claude Code, Hermes Agent, Kimi Code and OpenClaw." in result.stdout
    recorded = {entry["agent"] for entry in manifest.load()["installs"].values()}
    assert recorded == {"claude", "hermes", "kimi", "openclaw"}
    assert (machine.claude / "settings.json").exists() and (machine.kimi / "config.toml").exists()
    assert not machine.codex.exists()

    result = runner.invoke(app, ["uninstall", "all", "--verbose"])
    assert result.exit_code == 0, result.output
    assert "== codex" not in result.stdout
    assert _summary(result.stdout) == {"claude": "ok", "hermes": "ok", "kimi": "ok", "openclaw": "ok"}
    assert not manifest.manifest_path().exists()
    after = _snapshot(machine.home, machine.hermes_fake.home)
    assert after == before

    result = runner.invoke(app, ["uninstall", "all"])
    assert result.exit_code == 0, result.output
    assert "No agent is recorded" in result.stdout


def test_setup_all_continues_past_a_failing_agent(env, api_mock):
    # Hermes's home exists, so it is detected, but `hermes` is not on PATH: its setup fails.
    env.hermes.mkdir()
    result = runner.invoke(app, ["setup", "all", "--verbose"])
    assert result.exit_code == 1, result.output
    assert "hermes: hermes is not on PATH" in result.stderr
    assert _summary(result.stdout) == {
        "claude": "ok",
        "codex": "ok",
        "hermes": "failed",
        "kimi": "skipped",
        "openclaw": "skipped",
    }
    assert (env.claude / "settings.json").exists() and (env.codex / "hooks.json").exists()


def test_setup_all_skips_agents_that_cannot_take_the_options(machine):
    result = runner.invoke(app, ["setup", "all", "--no-hooks", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "== hermes: skipped (--no-hooks does not apply to Hermes Agent" in result.stdout
    assert _summary(result.stdout)["kimi"] == "ok"


def test_setup_all_project_scope_runs_project_capable_agents(machine, monkeypatch):
    repo = git_init(machine.tmp / "repo")
    monkeypatch.chdir(repo)
    result = runner.invoke(app, ["setup", "all", "--scope", "project", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "== hermes: skipped (Hermes Agent supports only user scope" in result.stdout
    for name in ("claude", "kimi", "openclaw"):
        assert f"== {name} (project scope) [dry run]" in result.stdout, name


def test_setup_all_with_nothing_detected_fails(env, api_mock):
    for fake in ("claude", "codex"):
        (env.tmp / "bin" / fake).unlink()
    result = runner.invoke(app, ["setup", "all", "--verbose"])
    assert result.exit_code == 1, result.output
    assert set(_summary(result.stdout).values()) == {"skipped"}
    assert "No supported agent was detected" in result.stderr


# ── several named targets ────────────────────────────────────────────────────


def test_named_targets_run_in_order_once_each_without_detection(env, api_mock):
    assert not env.kimi.exists()  # named agents are set up whether or not they are detected
    result = runner.invoke(app, ["setup", "kimi", "claude", "kimi", "--dry-run"])
    assert result.exit_code == 0, result.output
    out = result.stdout
    assert out.count("== kimi (user scope) [dry run]") == 1
    assert out.index("== kimi") < out.index("== claude")
    assert "detected:" not in out
    assert list(_summary(out)) == ["kimi", "claude"]


def test_a_single_target_prints_no_summary(env, api_mock):
    result = runner.invoke(app, ["setup", "claude", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "Summary" not in result.stdout


def test_named_targets_continue_past_a_failure(env, api_mock):
    result = runner.invoke(app, ["setup", "hermes", "codex", "--verbose"])  # no `hermes` on PATH
    assert result.exit_code == 1, result.output
    assert _summary(result.stdout) == {"hermes": "failed", "codex": "ok"}
    assert (env.codex / "hooks.json").exists()


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["setup", "all", "claude"], "`all` cannot be combined"),
        (["setup", "claude", "cursor"], "unknown agent 'cursor'"),
        (["uninstall", "codex", "all"], "`all` cannot be combined"),
    ],
)
def test_bad_targets_are_usage_errors(env, argv, message):
    result = runner.invoke(app, argv)
    assert result.exit_code == 2
    assert message in result.output


# ── hm uninstall ─────────────────────────────────────────────────────────────


def test_uninstall_all_removes_only_what_the_manifest_records(env, api_mock):
    assert runner.invoke(app, ["setup", "claude", "kimi"]).exit_code == 0
    result = runner.invoke(app, ["uninstall", "all", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert _summary(result.stdout) == {"claude": "ok", "kimi": "ok"}
    assert "dry run: nothing was changed" in result.stdout
    assert manifest.manifest_path().exists()
    result = runner.invoke(app, ["uninstall", "all"])
    assert result.exit_code == 0, result.output
    assert "== codex" not in result.stdout and "== hermes" not in result.stdout
    assert not manifest.manifest_path().exists()
    assert not (env.claude / "settings.json").exists() and not (env.kimi / "config.toml").exists()


def test_uninstall_several_named_agents(env, api_mock):
    assert runner.invoke(app, ["setup", "claude", "codex"]).exit_code == 0
    result = runner.invoke(app, ["uninstall", "codex", "claude", "kimi", "--verbose"])
    assert result.exit_code == 0, result.output
    assert _summary(result.stdout) == {"codex": "ok", "claude": "ok", "kimi": "ok"}
    assert "nothing recorded for kimi" in result.stdout
    assert not manifest.manifest_path().exists()


def test_uninstall_all_in_one_scope(env, api_mock, monkeypatch):
    repo = git_init(env.tmp / "repo")
    assert runner.invoke(app, ["setup", "claude"]).exit_code == 0
    monkeypatch.chdir(repo)
    assert runner.invoke(app, ["setup", "codex", "--scope", "project"]).exit_code == 0
    result = runner.invoke(app, ["uninstall", "all", "--scope", "project", "--verbose"])
    assert result.exit_code == 0, result.output
    assert "== codex" in result.stdout and "== claude" not in result.stdout
    assert {entry["agent"] for entry in manifest.load()["installs"].values()} == {"claude"}


def test_uninstall_all_reports_an_agent_this_hm_does_not_know(env, api_mock):
    assert runner.invoke(app, ["setup", "claude"]).exit_code == 0
    data = manifest.load()
    data["installs"]["cursor:user:/x"] = {"agent": "cursor", "scope": "user", "base": "/x", "files": {}, "dirs": []}
    manifest.manifest_path().write_text(json.dumps(data))
    result = runner.invoke(app, ["uninstall", "all", "--verbose"])
    assert result.exit_code == 1, result.output
    assert _summary(result.stdout) == {"claude": "ok", "cursor": "failed"}
    assert "an agent this hm does not know" in result.stderr
    assert list(manifest.load()["installs"]) == ["cursor:user:/x"]


# ── hm hook ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("agent", ["hermes", "openclaw", "cursor"])
def test_hook_runtime_only_for_hook_agents(env, agent):
    result = runner.invoke(app, ["hook", "stop", "--agent", agent], input="{}")
    assert result.exit_code == 2
    assert "expected claude or codex or kimi" in result.output
