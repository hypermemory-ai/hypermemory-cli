"""hm setup / uninstall / doctor for OpenClaw, and the installed OpenClaw plugin itself.

The plugin tests load the installed index.js with node through its own register(api), the
same entry point OpenClaw's loader calls, and point its hmPath at a recording fake hm.
"""

# ruff: noqa: F811  (pytest fixtures are imported from setup_env)

from __future__ import annotations

import json
import os
import shutil
import stat
import sys
from pathlib import Path

import pytest
import respx
from typer.testing import CliRunner

from hypermemory_cli.commands.tokens import prepare_report
from hypermemory_cli.main import app
from hypermemory_cli.setup import manifest, openclaw
from hypermemory_cli.setup.fileops import BLOCK_BEGIN
from hypermemory_cli.setup.paths import SetupError

from .setup_env import (  # noqa: F401  (fixtures)
    API,
    api_mock,
    env,
    git_init,
    read_json,
    real_config_untouched,
)
from .test_setup_command_refs import command_table, invocations, problems

runner = CliRunner()
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")

# What OpenClaw itself writes (strict JSON, two-space indent) after onboarding.
OPENCLAW_CONFIG = {
    "plugins": {"entries": {"anthropic": {"config": {"sessionCatalog": {"enabled": False}}}}},
    "agents": {"defaults": {"model": {"primary": "anthropic/claude-sonnet-4-6"}}},
    "meta": {"lastTouchedVersion": "2026.9.9"},
}
SEEDED_AGENTS_MD = "# AGENTS.md - Your Workspace\n\nThis folder is home. Treat it that way.\n"

FAKE_HM = """#!{python}
# Test fixture: a recording stand-in for the hm CLI.
import json, os, sys
with open(os.environ["FAKE_HM_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
mode = os.environ.get("FAKE_HM_MODE", "ok")
args = [a for a in sys.argv[1:] if a != "--json"]
if mode == "auth":
    sys.stderr.write(json.dumps({{"error": {{"message": "not authenticated: run hm login"}}}}) + "\\n")
    sys.exit(3)
if mode == "fail":
    sys.stderr.write(json.dumps({{"error": {{"message": "network unreachable"}}}}) + "\\n")
    sys.exit(9)
if args and args[0] == "recall":
    results = [] if mode == "empty" else [
        {{"key": "decision_deploy_blue_green", "node_type": "decision", "description": "Deploys use blue/green."}}
    ]
    print(json.dumps({{"count": len(results), "results": results}}))
else:
    print(json.dumps({{"status": "recorded"}}))
"""


def _snapshot(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def _write_config(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


@pytest.fixture
def oc(env, api_mock, monkeypatch):
    """An onboarded OpenClaw (config + seeded workspace) and a recording fake hm first on PATH."""
    _write_config(env.openclaw / "openclaw.json", OPENCLAW_CONFIG)
    (env.openclaw / "workspace").mkdir(parents=True)
    (env.openclaw / "workspace" / "AGENTS.md").write_text(SEEDED_AGENTS_MD, encoding="utf-8")
    hm = env.tmp / "bin" / "hm"
    hm.write_text(FAKE_HM.format(python=sys.executable), encoding="utf-8")
    hm.chmod(hm.stat().st_mode | stat.S_IXUSR)
    log = env.tmp / "fake-hm.log"
    monkeypatch.setenv("FAKE_HM_LOG", str(log))
    monkeypatch.setenv("FAKE_HM_MODE", "ok")
    env.hm = hm
    env.hm_log = log
    env.config = env.openclaw / "openclaw.json"
    env.api_mock = api_mock
    return env


def _hm_calls(env) -> list[list[str]]:
    if not env.hm_log.exists():
        return []
    return [json.loads(line) for line in env.hm_log.read_text(encoding="utf-8").splitlines()]


def _plugin_dir(env) -> Path:
    return env.hm_dir / "openclaw" / openclaw.PLUGIN_ID


# ── setup ────────────────────────────────────────────────────────────────────


class TestInstallUser:
    def test_writes_plugin_config_skill_and_block(self, oc):
        report = openclaw.install("user", cwd=oc.tmp)
        plugin = _plugin_dir(oc)
        assert sorted(p.name for p in plugin.iterdir()) == sorted(openclaw.PLUGIN_FILES)
        assert json.loads((plugin / "openclaw.plugin.json").read_text())["id"] == "hypermemory-cli"

        config = read_json(oc.config)
        entry = config["plugins"]["entries"]["hypermemory-cli"]
        assert entry == {
            "enabled": True,
            "hooks": {"allowConversationAccess": True},
            "config": {"hmPath": str(oc.hm), "stateDir": str(oc.hm_dir / "hook-state" / "openclaw")},
        }
        assert config["plugins"]["load"]["paths"] == [str(plugin)]
        # Everything OpenClaw wrote is preserved.
        assert config["plugins"]["entries"]["anthropic"] == OPENCLAW_CONFIG["plugins"]["entries"]["anthropic"]
        assert config["agents"] == OPENCLAW_CONFIG["agents"] and config["meta"] == OPENCLAW_CONFIG["meta"]
        assert "allow" not in config["plugins"]  # never turns on an exclusive allowlist

        skill = oc.openclaw / "skills" / "hypermemory-cli" / "SKILL.md"
        assert skill.read_text().startswith("---\nname: hypermemory-cli")
        agents_md = (oc.openclaw / "workspace" / "AGENTS.md").read_text()
        assert agents_md.startswith(SEEDED_AGENTS_MD.rstrip())
        assert BLOCK_BEGIN in agents_md and "# HyperMemory (hm CLI)" in agents_md
        assert any("record  openclaw:user:" in line for line in report.lines)

    def test_rerun_is_idempotent_and_keeps_the_original_values(self, oc):
        openclaw.install("user", cwd=oc.tmp)
        first = _snapshot(oc.home)
        recorded = manifest.load()["installs"]
        report = openclaw.install("user", cwd=oc.tmp)
        assert {k: v for k, v in _snapshot(oc.home).items() if "setup-manifest" not in k} == {
            k: v for k, v in first.items() if "setup-manifest" not in k
        }
        again = manifest.load()["installs"]
        key = next(iter(again))
        assert again[key]["openclaw_config"] == recorded[key]["openclaw_config"]
        assert not any(line.startswith(("set ", "add ", "create")) for line in report.lines)

    def test_restrictive_allowlist_gets_the_plugin(self, oc):
        _write_config(oc.config, {**OPENCLAW_CONFIG, "plugins": {**OPENCLAW_CONFIG["plugins"], "allow": ["voice"]}})
        openclaw.install("user", cwd=oc.tmp)
        assert read_json(oc.config)["plugins"]["allow"] == ["voice", "hypermemory-cli"]

    @pytest.mark.parametrize(
        ("plugins", "message"),
        [
            ({"enabled": False}, "plugins.enabled: false"),
            ({"deny": ["hypermemory-cli"]}, "plugins.deny"),
        ],
    )
    def test_refuses_a_config_that_blocks_the_plugin(self, oc, plugins, message):
        _write_config(oc.config, {"plugins": plugins})
        before = _snapshot(oc.home)
        with pytest.raises(SetupError, match=message):
            openclaw.install("user", cwd=oc.tmp)
        assert _snapshot(oc.home) == before

    def test_refuses_json5(self, oc):
        oc.config.write_text("{\n  // comment\n  plugins: {},\n}\n")
        with pytest.raises(SetupError, match="JSON5"):
            openclaw.install("user", cwd=oc.tmp)

    def test_creates_a_missing_config_and_skips_a_missing_agents_md(self, oc):
        oc.config.unlink()
        (oc.openclaw / "workspace" / "AGENTS.md").unlink()
        report = openclaw.install("user", cwd=oc.tmp)
        assert read_json(oc.config)["plugins"]["entries"]["hypermemory-cli"]["enabled"] is True
        assert oct(oc.config.stat().st_mode & 0o777) == "0o600"
        assert not (oc.openclaw / "workspace" / "AGENTS.md").exists()
        assert any("openclaw setup" in warning for warning in report.warnings)

    def test_workspace_from_config(self, oc):
        workspace = oc.tmp / "ws"
        workspace.mkdir()
        (workspace / "AGENTS.md").write_text("# mine\n")
        _write_config(oc.config, {"agents": {"defaults": {"workspace": str(workspace)}}})
        openclaw.install("user", cwd=oc.tmp)
        assert BLOCK_BEGIN in (workspace / "AGENTS.md").read_text()
        assert BLOCK_BEGIN not in (oc.openclaw / "workspace" / "AGENTS.md").read_text()

    def test_dry_run_writes_nothing(self, oc):
        before = _snapshot(oc.home)
        report = openclaw.install("user", cwd=oc.tmp, dry_run=True)
        assert _snapshot(oc.home) == before
        assert report.lines[-1] == "dry run: nothing was written"

    def test_no_hooks_installs_only_skill_and_block(self, oc):
        openclaw.install("user", cwd=oc.tmp, hooks=False)
        assert not _plugin_dir(oc).exists()
        assert read_json(oc.config) == OPENCLAW_CONFIG
        assert (oc.openclaw / "skills" / "hypermemory-cli" / "SKILL.md").exists()

    def test_absent_openclaw(self, env, api_mock):
        # The env fixture keeps every real `openclaw` off PATH, and its state dir does not exist.
        with pytest.raises(SetupError, match="OpenClaw was not found"):
            openclaw.install("user", cwd=env.tmp)
        result = runner.invoke(app, ["setup", "all", "--verbose"])
        assert result.exit_code == 0, result.output
        assert "== openclaw: skipped (not detected: no `openclaw` on PATH" in result.output
        assert "== claude (user scope)" in result.output
        assert not env.openclaw.exists()
        assert runner.invoke(app, ["setup", "openclaw"]).exit_code == 1


class TestInstallProject:
    def test_project_scope_layout(self, oc):
        repo = git_init(oc.tmp / "repo")
        report = openclaw.install("project", cwd=repo)
        plugin = repo / ".openclaw" / "extensions" / "hypermemory-cli"
        assert (plugin / "index.js").exists()
        assert (repo / "skills" / "hypermemory-cli" / "SKILL.md").exists()
        assert not (repo / "AGENTS.md").exists()
        config = read_json(oc.config)
        assert config["plugins"]["entries"]["hypermemory-cli"]["enabled"] is True
        assert "load" not in config["plugins"]  # discovered from the workspace, not globally
        assert any("AGENTS.md is also Codex's file" in line for line in report.lines)


# ── uninstall ────────────────────────────────────────────────────────────────


class TestUninstall:
    def test_reverses_user_setup_exactly(self, oc):
        before = _snapshot(oc.home)
        result = runner.invoke(app, ["setup", "openclaw"])
        assert result.exit_code == 0, result.output
        # The plugin ran a turn, so its turn counter exists too.
        counters = oc.hm_dir / "hook-state" / "openclaw"
        counters.mkdir(parents=True)
        (counters / "s1.json").write_text('{"turns": 3}\n')
        result = runner.invoke(app, ["uninstall", "openclaw"])
        assert result.exit_code == 0, result.output
        assert _snapshot(oc.home) == before
        assert not (oc.hm_dir / "openclaw").exists()

    def test_restores_previous_values(self, oc):
        config = json.loads(json.dumps(OPENCLAW_CONFIG))
        config["plugins"]["entries"]["hypermemory-cli"] = {"enabled": False}
        config["plugins"]["allow"] = ["voice"]
        config["plugins"]["load"] = {"paths": ["/opt/other-plugin"]}
        _write_config(oc.config, config)
        before = oc.config.read_bytes()
        openclaw.install("user", cwd=oc.tmp)
        installed = read_json(oc.config)["plugins"]
        assert installed["entries"]["hypermemory-cli"]["enabled"] is True
        assert installed["load"]["paths"] == ["/opt/other-plugin", str(_plugin_dir(oc))]
        openclaw.uninstall(scope=None, cwd=oc.tmp)
        assert oc.config.read_bytes() == before

    def test_deletes_a_config_it_created(self, oc):
        oc.config.unlink()
        openclaw.install("user", cwd=oc.tmp)
        openclaw.uninstall(scope=None, cwd=oc.tmp)
        assert not oc.config.exists()

    def test_keeps_user_edits_outside_its_keys(self, oc):
        openclaw.install("user", cwd=oc.tmp)
        config = read_json(oc.config)
        config["gateway"] = {"port": 19001}
        config["plugins"]["load"]["paths"].append("/opt/added-later")
        _write_config(oc.config, config)
        openclaw.uninstall(scope=None, cwd=oc.tmp)
        after = read_json(oc.config)
        assert after["gateway"] == {"port": 19001}
        assert after["plugins"]["load"]["paths"] == ["/opt/added-later"]
        assert "hypermemory-cli" not in after["plugins"]["entries"]

    def test_shared_entry_survives_until_the_last_install(self, oc):
        before = _snapshot(oc.home)
        repo = git_init(oc.tmp / "repo")
        repo_before = _snapshot(repo)
        openclaw.install("user", cwd=oc.tmp)
        openclaw.install("project", cwd=repo)
        openclaw.uninstall(scope="user", cwd=oc.tmp)
        config = read_json(oc.config)
        assert config["plugins"]["entries"]["hypermemory-cli"]["enabled"] is True
        assert "load" not in config["plugins"]
        openclaw.uninstall(scope="project", cwd=repo)
        assert _snapshot(oc.home) == before
        assert _snapshot(repo) == repo_before

    def test_dry_run_changes_nothing(self, oc):
        openclaw.install("user", cwd=oc.tmp)
        installed = _snapshot(oc.home)
        report = openclaw.uninstall(scope=None, cwd=oc.tmp, dry_run=True)
        assert _snapshot(oc.home) == installed
        assert any("plugins.entries.hypermemory-cli" in line for line in report.lines)

    def test_other_agents_are_untouched(self, oc):
        result = runner.invoke(app, ["setup", "claude"])
        assert result.exit_code == 0, result.output
        claude_files = _snapshot(oc.claude)
        openclaw.install("user", cwd=oc.tmp)
        openclaw.uninstall(scope=None, cwd=oc.tmp)
        assert _snapshot(oc.claude) == claude_files
        assert set(manifest.load()["installs"]) == {f"claude:user:{oc.claude}"}


# ── the plugin ───────────────────────────────────────────────────────────────


def _installed_config(env) -> dict:
    return read_json(env.config)["plugins"]["entries"]["hypermemory-cli"]["config"]


def _prompt_hook(env, prompt, **ctx):
    event = {"prompt": prompt, "messages": []}
    context = {"trigger": "user", "sessionId": "s-1", "agentId": "main", **ctx}
    return openclaw.run_plugin_hook(_plugin_dir(env), _installed_config(env), "before_prompt_build", event, context)


def _turn(user_text, *assistant_parts, usage=None):
    assistant = {"role": "assistant", "content": list(assistant_parts), "provider": "stub", "model": "stub-model"}
    if usage is not None:
        assistant["usage"] = usage
    return [
        {"role": "user", "content": [{"type": "text", "text": "earlier question"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "earlier answer"}]},
        {"role": "user", "content": [{"type": "text", "text": user_text}]},
        assistant,
    ]


def _end_hook(env, messages, success=True, **ctx):
    event = {"messages": messages, "success": success, "runId": "run-1", "durationMs": 812}
    context = {
        "trigger": "user",
        "sessionId": "s-1",
        "sessionKey": "agent:main:main",
        "agentId": "main",
        "runId": "run-1",
        "modelProviderId": "stub",
        "modelId": "stub-model",
        **ctx,
    }
    return openclaw.run_plugin_hook(_plugin_dir(env), _installed_config(env), "agent_end", event, context)


@needs_node
class TestPlugin:
    def test_registers_both_hooks_and_injects_recall(self, oc):
        openclaw.install("user", cwd=oc.tmp)
        outcome = _prompt_hook(oc, "How do we deploy the API?")
        assert outcome["registered"] == ["before_prompt_build", "agent_end"]
        result = outcome["result"]
        assert result["prependContext"].startswith("HyperMemory recall for this message")
        assert "decision_deploy_blue_green [decision]: Deploys use blue/green." in result["prependContext"]
        assert result["appendSystemContext"] == openclaw.protocol_text()
        assert _hm_calls(oc) == [
            ["--json", "recall", "How do we deploy the API?", "--max-results", "8", "--session-id", "s-1"]
        ]

    def test_prefers_the_explicit_request_over_the_prompt(self, oc):
        openclaw.install("user", cwd=oc.tmp)
        event = {"prompt": "history...\nDeploy?", "currentUserMessage": "Deploy?", "messages": []}
        openclaw.run_plugin_hook(
            _plugin_dir(oc), _installed_config(oc), "before_prompt_build", event, {"trigger": "user"}
        )
        assert _hm_calls(oc)[0][:3] == ["--json", "recall", "Deploy?"]

    @pytest.mark.parametrize(
        ("mode", "expected"),
        [
            ("empty", "no matching memories"),
            ("fail", "HyperMemory recall: failed (network unreachable)"),
            ("auth", "Ask the user to run `hm login`"),
        ],
    )
    def test_recall_fails_open(self, oc, monkeypatch, mode, expected):
        openclaw.install("user", cwd=oc.tmp)
        monkeypatch.setenv("FAKE_HM_MODE", mode)
        outcome = _prompt_hook(oc, "How do we deploy the API?")
        assert expected in outcome["result"]["prependContext"]
        if mode != "empty":
            assert any(level == "warn" for level, _ in outcome["logs"])

    def test_missing_hm_fails_open(self, oc):
        openclaw.install("user", cwd=oc.tmp)
        config = {**_installed_config(oc), "hmPath": str(oc.tmp / "gone" / "hm")}
        event = {"prompt": "Deploy?", "messages": []}
        outcome = openclaw.run_plugin_hook(
            _plugin_dir(oc), config, "before_prompt_build", event, {}, env={**os.environ, "PATH": "/usr/bin:/bin"}
        )
        assert "hm was not found" in outcome["result"]["prependContext"]

    def test_lightweight_heartbeat_and_empty_requests_skip_recall(self, oc):
        openclaw.install("user", cwd=oc.tmp)
        assert "lightweight" in _prompt_hook(oc, "thanks")["result"]["prependContext"]
        assert _prompt_hook(oc, "Deploy?", trigger="heartbeat")["result"] is None
        assert "prependContext" not in _prompt_hook(oc, "  ")["result"]
        assert _hm_calls(oc) == []

    def test_agent_end_records_timeline_and_exact_tokens(self, oc):
        openclaw.install("user", cwd=oc.tmp)
        usage = {"input": 1180, "output": 50, "cacheRead": 300, "cacheWrite": 20, "totalTokens": 1550}
        _end_hook(oc, _turn("How do we deploy?", {"type": "text", "text": "Blue/green."}, usage=usage))
        timeline, tokens = _hm_calls(oc)
        assert timeline[:2] == ["--json", "timeline-write"]
        assert timeline[2] == 'OpenClaw turn 1 (agent main): asked "How do we deploy?"; answered "Blue/green."'
        meta = json.loads(timeline[4])
        assert meta["session_key"] == "agent:main:main" and meta["run_id"] == "run-1" and meta["source"] == "openclaw"
        assert tokens[:2] == ["--json", "hm_tokens"]
        report = json.loads(tokens[2])
        assert prepare_report(report) == report  # the CLI accepts it unchanged
        assert report == {
            **report,
            "ai_tool": "openclaw",
            "provider": "stub",
            "model": "stub-model",
            "session_id": "s-1",
            "turn_sequence": 1,
            "measurement_quality": "client_exact",
            "input_tokens": 1200,
            "output_tokens": 50,
            "cache_tokens": 300,
            "total_tokens": 1550,
            "segments": [{"category": "chatting", "weight": 100}],
        }
        # The next turn of the session counts on.
        _end_hook(oc, _turn("And rollbacks?", {"type": "text", "text": "Flip back."}, usage=usage), runId="run-2")
        assert json.loads(_hm_calls(oc)[3][2])["turn_sequence"] == 2

    def test_segments_follow_the_tool_calls(self, oc):
        openclaw.install("user", cwd=oc.tmp)
        parts = [
            {"type": "toolCall", "name": "exec", "arguments": {"command": "hm --json recall 'deploy'"}},
            {"type": "toolCall", "name": "apply_patch", "arguments": {"patch": "..."}},
            {"type": "toolCall", "name": "exec", "arguments": {"command": "pytest -q"}},
            {"type": "toolCall", "name": "web_search", "arguments": {"query": "x"}},
            {"type": "text", "text": "Done."},
        ]
        _end_hook(oc, _turn("Fix the deploy script", *parts))
        timeline, tokens = _hm_calls(oc)
        report = json.loads(tokens[2])
        assert report["segments"] == [
            {"category": "coding", "weight": 50},
            {"category": "memory", "weight": 25},
            {"category": "research", "weight": 25},
        ]
        assert sum(s["weight"] for s in report["segments"]) == 100
        assert report["measurement_quality"] == "self_estimated" and report["estimation_bias"] == "high"
        assert prepare_report(report) == report
        assert "tools used: exec, apply_patch, web_search" in timeline[2]

    def test_agent_end_skips_failed_lightweight_and_empty_turns(self, oc):
        openclaw.install("user", cwd=oc.tmp)
        _end_hook(oc, _turn("Deploy?", {"type": "text", "text": "x"}), success=False)
        _end_hook(oc, _turn("thanks", {"type": "text", "text": "You're welcome."}))
        _end_hook(oc, [])
        _end_hook(oc, _turn("Deploy?", {"type": "text", "text": "x"}), trigger="heartbeat")
        assert _hm_calls(oc) == []

    def test_agent_end_fails_open(self, oc, monkeypatch):
        openclaw.install("user", cwd=oc.tmp)
        monkeypatch.setenv("FAKE_HM_MODE", "fail")
        outcome = _end_hook(oc, _turn("Deploy?", {"type": "text", "text": "x"}))
        warnings = [message for level, message in outcome["logs"] if level == "warn"]
        assert any("timeline-write failed" in w for w in warnings) and any("hm_tokens failed" in w for w in warnings)

    def test_every_hm_call_the_plugin_makes_exists_and_is_accepted(self, oc, monkeypatch):
        openclaw.install("user", cwd=oc.tmp)
        _prompt_hook(oc, "How do we deploy the API?")
        parts = [{"type": "toolCall", "name": "exec", "arguments": {"command": "ls"}}, {"type": "text", "text": "ok"}]
        _end_hook(oc, _turn("Fix the deploy script", *parts))
        calls = _hm_calls(oc)
        assert [c[1] for c in calls] == ["recall", "timeline-write", "hm_tokens"]
        table = command_table()
        assert [problems(c, table) for c in calls] == [[], [], []]
        # Run the exact argv through the real CLI against a mocked API.
        base = f"{API}/api/v1/memory"
        with respx.mock(assert_all_called=True) as mock:
            mock.post(f"{base}/recall").respond(json={"results": []})
            timeline = mock.post(f"{base}/timeline/write").respond(json={"status": "ok"})
            tokens = mock.post(f"{base}/hm_tokens").respond(json={"status": "recorded"})
            for argv in calls:
                result = runner.invoke(app, argv)
                assert result.exit_code == 0, (argv, result.output)
        assert json.loads(timeline.calls.last.request.content)["meta"]["plugin"] == "hypermemory-cli"
        sent = json.loads(tokens.calls.last.request.content)
        assert sent["segments"] == [{"category": "coding", "weight": 100}]


# ── doctor ───────────────────────────────────────────────────────────────────


def _doctor_checks(env) -> dict[str, dict]:
    env.api_mock.get(f"{API}/health").respond(text="ok")
    env.api_mock.get(f"{API}/api/v1/memory/overview").respond(json={"total_nodes": 42})
    result = runner.invoke(app, ["--json", "doctor"])
    data = json.loads(result.stdout)
    return {c["name"]: c for c in data["checks"] if c["name"].startswith("openclaw")}


@needs_node
class TestDoctor:
    def test_healthy_install(self, oc, monkeypatch):
        openclaw.install("user", cwd=oc.tmp)
        which = shutil.which
        monkeypatch.setattr(openclaw.shutil, "which", lambda name: None if name == "openclaw" else which(name))
        checks = _doctor_checks(oc)
        statuses = {name: check["status"] for name, check in checks.items()}
        assert statuses["openclaw (user) openclaw.json"] == "pass"
        assert statuses["openclaw (user) hm"] == "pass"
        assert statuses["openclaw (user) plugin self-test"] == "pass", checks
        assert statuses["openclaw (user) index.js"] == "pass"
        assert statuses["openclaw (user) SKILL.md"] == "pass"
        assert statuses["openclaw (user) instructions"] == "pass"
        assert statuses["openclaw (user) OpenClaw runtime"] == "warn"  # no openclaw binary in the test

    def test_reports_a_blocked_plugin(self, oc, monkeypatch):
        openclaw.install("user", cwd=oc.tmp)
        config = read_json(oc.config)
        config["plugins"]["entries"]["hypermemory-cli"]["hooks"]["allowConversationAccess"] = False
        _write_config(oc.config, config)
        monkeypatch.setenv("FAKE_HM_MODE", "auth")
        checks = _doctor_checks(oc)
        assert checks["openclaw (user) openclaw.json"]["status"] == "fail"
        assert "allowConversationAccess" in checks["openclaw (user) openclaw.json"]["detail"]
        assert checks["openclaw (user) plugin self-test"]["status"] == "fail"

    def test_runtime_check_reads_openclaw_inspect(self, oc, monkeypatch):
        openclaw.install("user", cwd=oc.tmp)
        inspect = {
            "plugin": {"enabled": True, "status": "loaded", "rootDir": str(_plugin_dir(oc))},
            "typedHooks": [{"name": "agent_end"}, {"name": "before_prompt_build"}],
            "policy": {"allowConversationAccess": True},
        }
        fake = oc.tmp / "bin" / "openclaw"
        fake.write_text(f"#!/bin/sh\ncat <<'EOF'\n{json.dumps(inspect)}\nEOF\n")
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        checks = _doctor_checks(oc)
        assert checks["openclaw (user) OpenClaw runtime"]["status"] == "pass", checks


def test_installed_text_has_only_real_hm_commands(oc):
    openclaw.install("user", cwd=oc.tmp)
    table = command_table()
    texts = [openclaw.protocol_text(), (oc.openclaw / "workspace" / "AGENTS.md").read_text()]
    found = [tokens for text in texts for tokens in invocations(text)]
    assert {tokens[0] for tokens in found if tokens[0] != "--json"} | {
        tokens[1] for tokens in found if tokens and tokens[0] == "--json"
    } >= {"recall", "overview", "nodes", "find", "store", "update", "forget", "relate"}
    assert [p for tokens in found for p in problems(tokens, table)] == []


@needs_node
def test_plugin_injected_text_has_only_real_hm_commands(oc, monkeypatch):
    openclaw.install("user", cwd=oc.tmp)
    texts = []
    for mode in ("ok", "empty", "fail", "auth"):
        monkeypatch.setenv("FAKE_HM_MODE", mode)
        result = _prompt_hook(oc, "How do we deploy the API?")["result"]
        texts += [result["prependContext"], result["appendSystemContext"]]
    texts.append(_prompt_hook(oc, "ok")["result"]["prependContext"])
    table = command_table()
    found = [tokens for text in texts for tokens in invocations(text)]
    assert len(found) > 10
    assert [p for tokens in found for p in problems(tokens, table)] == []
