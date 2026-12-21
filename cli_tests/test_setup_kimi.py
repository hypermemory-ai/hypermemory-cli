"""hm setup / uninstall / doctor / hook for Kimi Code CLI (see cli/docs/agents/kimi.md)."""

# ruff: noqa: F811  (pytest fixtures are imported from setup_env)

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from hypermemory_cli.main import app
from hypermemory_cli.setup import doctor, installer, kimi, manifest
from hypermemory_cli.setup.paths import SetupError, hook_state_dir

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover
    import tomli as tomllib

from .setup_env import (  # noqa: F401  (fixtures)
    API,
    api_mock,
    env,
    git_init,
    real_config_untouched,
)

runner = CliRunner()
RECALL_URL = f"{API}/api/v1/memory/recall"

EXISTING_CONFIG = """\
default_model = "kimi-code/k3"
default_permission_mode = "manual"

[providers."managed:kimi-code"]
type = "kimi"
base_url = "https://api.kimi.com/coding/v1"
api_key = ""

# graft keeps the agent on its index
[[hooks]]
event = "PreToolUse"
matcher = "Bash"
command = "node ~/.kimi-code/hooks/check-bash.mjs"
timeout = 5

[thinking]
enabled = true
"""


@pytest.fixture
def kenv(env, monkeypatch):
    monkeypatch.setenv("KIMI_CODE_HOME", str(env.home / ".kimi-code"))
    env.kimi = env.home / ".kimi-code"
    return env


def _config(env) -> dict:
    return tomllib.loads((env.kimi / "config.toml").read_text(encoding="utf-8"))


def _ours(hooks_list: list[dict]) -> list[dict]:
    return [h for h in hooks_list if "hm-hook.sh" in h["command"]]


def _snapshot(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def _hook(event: str, payload: dict | str, *, env_vars: dict | None = None):
    stdin = payload if isinstance(payload, str) else json.dumps(payload)
    return runner.invoke(app, ["hook", event, "--agent", "kimi"], input=stdin, env=env_vars)


def _prompt(text: str, session: str = "session_k1", **extra) -> dict:
    return {
        "hook_event_name": "UserPromptSubmit",
        "session_id": session,
        "cwd": os.getcwd(),
        "client_type": "kimi_code_cli",
        "prompt": [{"type": "text", "text": text}],
        "is_steer": False,
        **extra,
    }


def _bash(command: str, session: str = "session_k1") -> dict:
    return {
        "hook_event_name": "PreToolUse",
        "session_id": session,
        "cwd": os.getcwd(),
        "tool_name": "Bash",
        "tool_input": {"command": command, "description": "x"},
        "tool_call_id": "call_1",
    }


def _stop(session: str = "session_k1") -> dict:
    return {"hook_event_name": "Stop", "session_id": session, "cwd": os.getcwd(), "stop_hook_active": False}


def _stop_decision(result) -> str | None:
    assert result.exit_code == 0, result.output
    if not result.stdout.strip():
        return None
    data = json.loads(result.stdout)
    assert data["hookSpecificOutput"]["permissionDecision"] == "deny"
    return data["hookSpecificOutput"]["permissionDecisionReason"]


def _recall(api_mock):
    api_mock.post(RECALL_URL).mock(
        return_value=httpx.Response(
            200, json={"results": [{"key": "decision_blue_green", "node_type": "decision", "description": "BG."}]}
        )
    )


# ── config.toml editing ──────────────────────────────────────────────────────


class TestToml:
    def test_append_and_remove_restore_exact_bytes(self, tmp_path):
        path = tmp_path / "config.toml"
        commands = {e: f'/bin/sh "/x/hm-hook.sh" hook {a} --agent kimi' for e, (a, _m, _t) in kimi.HOOKS.items()}
        tables = [kimi.hook_table(e, c) for e, c in commands.items()]
        updated = kimi.with_hooks(EXISTING_CONFIG, tables, path)
        assert updated.startswith(EXISTING_CONFIG)
        hooks_list = tomllib.loads(updated)["hooks"]
        assert len(hooks_list) == 1 + len(kimi.HOOKS)
        pre = next(h for h in hooks_list if h["event"] == "PreToolUse" and "hm-hook" in h["command"])
        assert pre == {"event": "PreToolUse", "matcher": "^Bash$", "command": commands["PreToolUse"], "timeout": 10}
        assert all(set(h) <= {"event", "matcher", "command", "timeout"} for h in hooks_list)
        restored, removed = kimi.without_hooks(updated, set(commands.values()), path)
        assert removed == len(kimi.HOOKS)
        assert restored == EXISTING_CONFIG

    def test_remove_keeps_foreign_tables_and_comments_between_ours(self, tmp_path):
        path = tmp_path / "config.toml"
        ours = '/bin/sh "/x/hm-hook.sh" hook stop --agent kimi'
        text = (
            kimi.with_hooks("a = 1\n", [kimi.hook_table("Stop", ours)], path)
            + '\n# my own hook\n[[hooks]]\nevent = "Stop"\ncommand = "notify"\n'
        )
        restored, removed = kimi.without_hooks(text, {ours}, path)
        assert removed == 1
        assert restored == 'a = 1\n\n# my own hook\n[[hooks]]\nevent = "Stop"\ncommand = "notify"\n'

    def test_remove_after_kimi_dropped_the_comments(self, tmp_path):
        """Kimi rewrites config.toml itself; the tables are found by command, not by comment."""
        path = tmp_path / "config.toml"
        ours = '/bin/sh "/x/hm-hook.sh" hook stop --agent kimi'
        text = f'x = 1\n[[hooks]]\nevent = "Stop"\ncommand = {json.dumps(ours)}\ntimeout = 10\n[tools]\ny = 2\n'
        restored, removed = kimi.without_hooks(text, {ours}, path)
        assert removed == 1
        assert tomllib.loads(restored) == {"x": 1, "tools": {"y": 2}}

    def test_inline_hooks_array_is_refused(self, tmp_path):
        with pytest.raises(SetupError, match=r"\[\[hooks\]\] tables"):
            kimi.with_hooks("hooks = []\n", [kimi.hook_table("Stop", "c")], tmp_path / "c.toml")

    def test_broken_toml_is_refused(self, tmp_path):
        with pytest.raises(SetupError, match="not valid TOML"):
            kimi.parse_config("a = [", tmp_path / "c.toml")


# ── setup / uninstall ────────────────────────────────────────────────────────


def test_user_install_writes_hooks_skill_block_and_manifest(kenv, api_mock):
    kenv.kimi.mkdir()
    (kenv.kimi / "config.toml").write_text(EXISTING_CONFIG)
    (kenv.kimi / "AGENTS.md").write_text("# Mine\n\nKeep this.\n")
    result = runner.invoke(app, ["setup", "kimi"])
    assert result.exit_code == 0, result.output
    text = (kenv.kimi / "config.toml").read_text()
    assert text.startswith(EXISTING_CONFIG)
    ours = _ours(_config(kenv)["hooks"])
    shim = kenv.kimi / "hooks" / "hypermemory" / "hm-hook.sh"
    assert {h["event"] for h in ours} == set(kimi.HOOKS)
    for hook in ours:
        arg = kimi.HOOKS[hook["event"]][0]
        assert hook["command"] == f'/bin/sh "{shim}" hook {arg} --agent kimi'
    assert shim.stat().st_mode & stat.S_IXUSR
    assert "pre-tool-use" in shim.read_text() and kimi.PROJECT_ROOT_ENV not in shim.read_text()
    skill_text = (kenv.kimi / "skills" / "hypermemory-cli" / "SKILL.md").read_text()
    assert skill_text.startswith("---\nname: hypermemory-cli\n") and "description:" in skill_text
    agents_md = (kenv.kimi / "AGENTS.md").read_text()
    assert agents_md.startswith("# Mine\n\nKeep this.\n") and "hm timeline-write" in agents_md
    entry = manifest.installs_for(manifest.load(), "kimi")[f"kimi:user:{kenv.kimi}"]
    assert entry["hooks"]["format"] == "kimi-toml" and entry["hooks"]["created_file"] is False
    assert set(entry["files"]) == {str(shim), str(kenv.kimi / "skills" / "hypermemory-cli" / "SKILL.md")}
    assert "Kimi Code reads hooks only" not in result.output


def test_rerun_is_idempotent_and_uninstall_restores_everything(kenv, api_mock):
    kenv.kimi.mkdir()
    (kenv.kimi / "config.toml").write_text(EXISTING_CONFIG)
    before = _snapshot(kenv.home)
    installer.install("kimi", "user", cwd=kenv.tmp)
    first = _snapshot(kenv.home)
    report = installer.install("kimi", "user", cwd=kenv.tmp)
    assert all(not line.startswith("add") for line in report.lines)
    after = _snapshot(kenv.home)
    after.pop(".config/hypermemory/setup-manifest.json")
    first.pop(".config/hypermemory/setup-manifest.json")
    assert after == first
    result = runner.invoke(app, ["uninstall", "kimi"])
    assert result.exit_code == 0, result.output
    assert _snapshot(kenv.home) == before


def test_fresh_home_uninstall_removes_created_files_and_dirs(kenv, api_mock):
    installer.install("kimi", "user", cwd=kenv.tmp)
    assert (kenv.kimi / "config.toml").exists()
    installer.uninstall("kimi", scope=None, cwd=kenv.tmp)
    assert not kenv.kimi.exists()
    assert not manifest.manifest_path().exists()


def test_uninstall_keeps_settings_kimi_added_later(kenv, api_mock):
    installer.install("kimi", "user", cwd=kenv.tmp)
    path = kenv.kimi / "config.toml"
    path.write_text(path.read_text() + "\n[thinking]\nenabled = true\n")
    installer.uninstall("kimi", scope=None, cwd=kenv.tmp)
    assert tomllib.loads(path.read_text()) == {"thinking": {"enabled": True}}


def test_dry_run_writes_nothing(kenv, api_mock):
    before = _snapshot(kenv.home)
    result = runner.invoke(app, ["setup", "kimi", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "add     " in result.output and "dry run: nothing was written" in result.output
    assert _snapshot(kenv.home) == before


def test_no_hooks_installs_only_skill_and_block(kenv, api_mock):
    installer.install("kimi", "user", cwd=kenv.tmp, hooks=False)
    assert not (kenv.kimi / "config.toml").exists()
    assert (kenv.kimi / "skills" / "hypermemory-cli" / "SKILL.md").exists()


def test_moved_kimi_home_replaces_stale_hooks(kenv, api_mock, monkeypatch):
    installer.install("kimi", "user", cwd=kenv.tmp)
    entry = next(iter(manifest.installs_for(manifest.load(), "kimi").values()))
    entry["hooks"]["commands"]["Stop"] = '/bin/sh "/old/hm-hook.sh" hook stop --agent kimi'
    data = manifest.load()
    data["installs"][f"kimi:user:{kenv.kimi}"] = entry
    manifest.save(data)
    path = kenv.kimi / "config.toml"
    path.write_text(path.read_text() + "\n" + kimi.hook_table("Stop", entry["hooks"]["commands"]["Stop"]))
    report = installer.install("kimi", "user", cwd=kenv.tmp)
    assert any("1 stale" in line for line in report.lines)
    assert not any("/old/" in h["command"] for h in _config(kenv)["hooks"])


def test_project_scope(kenv, api_mock):
    repo = git_init(kenv.tmp / "repo")
    (repo / "AGENTS.md").write_text("# Codex block lives here\n")
    report = installer.install("kimi", "project", cwd=repo)
    shim = repo / ".kimi-code" / "hooks" / "hypermemory" / "hm-hook.sh"
    assert (repo / ".kimi-code" / "skills" / "hypermemory-cli" / "SKILL.md").exists()
    assert "hm timeline-write" in (repo / ".kimi-code" / "AGENTS.md").read_text()
    assert (repo / "AGENTS.md").read_text() == "# Codex block lives here\n"
    assert f"{kimi.PROJECT_ROOT_ENV}='{repo}'" in shim.read_text()
    assert all(str(shim) in h["command"] for h in _ours(_config(kenv)["hooks"]))
    assert any("Kimi Code reads hooks only" in w for w in report.warnings)
    installer.install("kimi", "user", cwd=kenv.tmp)
    assert len(_ours(_config(kenv)["hooks"])) == 2 * len(kimi.HOOKS)
    installer.uninstall("kimi", scope="project", cwd=repo)
    assert not (repo / ".kimi-code").exists()
    assert len(_ours(_config(kenv)["hooks"])) == len(kimi.HOOKS)


def test_setup_all_includes_kimi_when_its_home_exists(kenv, api_mock):
    result = runner.invoke(app, ["setup", "all", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "== kimi: skipped (not detected: no `kimi` on PATH" in result.output
    kenv.kimi.mkdir()
    result = runner.invoke(app, ["setup", "all", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "== kimi (user scope) [dry run]" in result.output
    assert f"detected: {kenv.kimi} exists" in result.output


# ── hook runtime ─────────────────────────────────────────────────────────────


def test_prompt_hook_injects_recall_protocol_and_skill(kenv, api_mock):
    _recall(api_mock)
    _hook("session-start", {"session_id": "session_k1", "source": "startup", "model": "kimi-code/k3"})
    result = _hook("user-prompt-submit", _prompt("How do we deploy the API?"))
    assert result.exit_code == 0, result.output
    message = json.loads(result.stdout)["message"]
    assert "decision_blue_green [decision]: BG." in message
    assert 'ai_tool "kimi_code"' in message and 'model "kimi-code/k3"' in message and 'provider "moonshot"' in message
    assert "turn_sequence 1" in message and "hm timeline-write" in message
    assert "hypermemory-cli SKILL v" in message
    query = json.loads(api_mock.calls.last.request.content)["query"]
    assert query == "How do we deploy the API?"
    second = json.loads(_hook("user-prompt-submit", _prompt("And the worker?")).stdout)["message"]
    assert "turn_sequence 2" in second


def test_env_model_alias_is_not_reported_as_model(kenv, api_mock):
    _recall(api_mock)
    _hook("session-start", {"session_id": "session_k1", "source": "startup", "model": kimi.ENV_MODEL})
    message = json.loads(_hook("user-prompt-submit", _prompt("Deploy?")).stdout)["message"]
    assert kimi.ENV_MODEL not in message and "model your model id" in message


def test_lightweight_prompt_skips_recall_and_stop(kenv, api_mock):
    route = api_mock.post(RECALL_URL)
    message = json.loads(_hook("user-prompt-submit", _prompt("thanks")).stdout)["message"]
    assert "lightweight" in message and not route.called
    assert _stop_decision(_hook("stop", _stop())) is None


def test_stop_blocks_once_until_both_commands_ran(kenv, api_mock):
    _recall(api_mock)
    _hook("user-prompt-submit", _prompt("Fix the deploy script"))
    reason = _stop_decision(_hook("stop", _stop()))
    assert reason and "BLOCKED by the HyperMemory Stop hook" in reason
    assert "`hm timeline-write` or `hm hm_tokens`" in reason and "only reminder" in reason
    result = _hook("stop", _stop())
    assert _stop_decision(result) is None and "was not persisted" in result.stderr


def test_stop_allows_after_persist_commands(kenv, api_mock):
    _recall(api_mock)
    _hook("user-prompt-submit", _prompt("Fix the deploy script"))
    _hook("pre-tool-use", _bash('hm --json timeline-write "fixed deploy"'))
    assert "`hm hm_tokens`" in _stop_decision(_hook("stop", _stop()))
    _hook("user-prompt-submit", _prompt("Next task"))
    _hook("pre-tool-use", _bash('hm --json timeline-write "x" && hm hm_tokens @report.json'))
    assert _stop_decision(_hook("stop", _stop())) is None
    _hook("pre-tool-use", _bash("ls"))  # later turns without a prompt (task notifications) stay allowed
    assert _stop_decision(_hook("stop", _stop())) is None


@pytest.mark.parametrize(
    ("command", "timeline", "tokens"),
    [
        ('hm timeline-write "x"', True, False),
        ("/usr/local/bin/hm --json hm_tokens '{}'", False, True),
        ("hm timeline-write --help", False, False),
        ("hm timeline --period 24h; hm hm_tokens -h", False, False),
        ("ohm timeline-write x", False, False),
        ("hm timeline-writer", False, False),
    ],
)
def test_persist_command_detection(command, timeline, tokens):
    assert kimi.ran_persist_command(command, "timeline") is timeline
    assert kimi.ran_persist_command(command, "tokens") is tokens


def test_subagent_stop_is_not_blocked(kenv, api_mock):
    _recall(api_mock)
    _hook("user-prompt-submit", _prompt("Explore and fix"))
    _hook("subagent-start", {"session_id": "session_k1", "agent_name": "explore", "prompt": "look"})
    result = _hook("stop", _stop())  # the sub-agent's own Stop
    assert _stop_decision(result) is None and "sub-agent is running" in result.stderr
    _hook("subagent-stop", {"session_id": "session_k1", "agent_name": "explore", "response": "done"})
    assert _stop_decision(_hook("stop", _stop())) is not None  # the main agent's Stop


def test_expired_subagent_no_longer_counts(kenv, api_mock):
    _recall(api_mock)
    _hook("user-prompt-submit", _prompt("Explore and fix"))
    _hook("subagent-start", {"session_id": "session_k1", "agent_name": "coder"})
    path = hook_state_dir("kimi") / "session_k1.json"
    state = json.loads(path.read_text())
    state["subagents"][0]["at"] = time.time() - kimi.SUBAGENT_MAX_AGE_SECONDS - 1
    path.write_text(json.dumps(state))
    assert _stop_decision(_hook("stop", _stop())) is not None


def test_steer_keeps_the_turn(kenv, api_mock):
    _recall(api_mock)
    _hook("user-prompt-submit", _prompt("Fix the deploy script"))
    _hook("pre-tool-use", _bash('hm timeline-write "x"'))
    message = json.loads(_hook("user-prompt-submit", _prompt("also the worker", is_steer=True)).stdout)["message"]
    assert "steers the running turn" in message
    _hook("pre-tool-use", _bash("hm hm_tokens '{}'"))
    assert _stop_decision(_hook("stop", _stop())) is None


def test_fail_open_paths(kenv, api_mock, monkeypatch):
    assert _hook("stop", "not json").exit_code == 0
    assert _hook("stop", "[1]").stdout == ""
    result = _hook("stop", _stop("../evil"))
    assert result.exit_code == 0 and result.stdout == "" and "no prompt" in result.stderr
    api_mock.post(RECALL_URL).mock(side_effect=httpx.ConnectError("down"))
    message = json.loads(_hook("user-prompt-submit", _prompt("Deploy?")).stdout)["message"]
    assert "recall: failed" in message
    monkeypatch.delenv("HYPERMEMORY_API_KEY")
    message = json.loads(_hook("user-prompt-submit", _prompt("Deploy?", session="session_k2")).stdout)["message"]
    assert "hm login" in message


def test_unknown_event_is_rejected(kenv):
    result = _hook("post-tool-use", {})
    assert result.exit_code != 0


def test_project_shim_is_inert_outside_its_repo(kenv, api_mock):
    repo = git_init(kenv.tmp / "repo")
    _recall(api_mock)
    outside = _prompt("Deploy?")
    outside["cwd"] = str(kenv.tmp)
    result = _hook("user-prompt-submit", outside, env_vars={kimi.PROJECT_ROOT_ENV: str(repo)})
    assert result.exit_code == 0 and result.stdout == ""
    inside = _prompt("Deploy?")
    inside["cwd"] = str(repo / "src")
    result = _hook("user-prompt-submit", inside, env_vars={kimi.PROJECT_ROOT_ENV: str(repo)})
    assert "message" in json.loads(result.stdout)


def test_user_hooks_stand_aside_in_a_project_install(kenv, api_mock):
    repo = git_init(kenv.tmp / "repo")
    installer.install("kimi", "project", cwd=repo)
    _recall(api_mock)
    inside = _prompt("Deploy?")
    inside["cwd"] = str(repo)
    assert _hook("user-prompt-submit", inside).stdout == ""
    outside = _prompt("Deploy?")
    outside["cwd"] = str(kenv.tmp)
    assert "message" in json.loads(_hook("user-prompt-submit", outside).stdout)


def test_parallel_pre_tool_use_hooks_do_not_lose_updates(kenv, api_mock):
    _recall(api_mock)
    _hook("user-prompt-submit", _prompt("Fix the deploy script"))
    payloads = [_bash('hm timeline-write "x"'), _bash("hm hm_tokens '{}'")] * 4
    procs = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                "from hypermemory_cli.main import main; main()",
                "hook",
                "pre-tool-use",
                "--agent",
                "kimi",
            ],
            stdin=subprocess.PIPE,
            env={**os.environ, "HOME": str(kenv.home)},
            text=True,
        )
        for _ in payloads
    ]
    for proc, payload in zip(procs, payloads, strict=True):
        proc.communicate(json.dumps(payload), timeout=60)
    state = json.loads((hook_state_dir("kimi") / "session_k1.json").read_text())
    assert state["current"]["ran"] == {"timeline": True, "tokens": True}


# ── the real shim ────────────────────────────────────────────────────────────


def _shim_with_logging_python(kenv, tmp_path) -> tuple[Path, Path]:
    """The installed shim, with its baked interpreter replaced by a wrapper that logs each start."""
    installer.install("kimi", "user", cwd=kenv.tmp)
    shim = kenv.kimi / "hooks" / "hypermemory" / "hm-hook.sh"
    log = tmp_path / "python-starts.log"
    wrapper = tmp_path / "python"
    wrapper.write_text(f'#!/bin/sh\necho start >> "{log}"\nexec "{sys.executable}" "$@"\n')
    wrapper.chmod(0o755)
    text = shim.read_text()
    baked = next(line for line in text.splitlines() if line.startswith("BAKED_PY="))
    shim.write_text(text.replace(baked, f"BAKED_PY='{wrapper}'"))
    return shim, log


def test_shim_screens_bash_calls_before_starting_python(kenv, api_mock, tmp_path):
    shim, log = _shim_with_logging_python(kenv, tmp_path)
    environ = {**os.environ, "HOME": str(kenv.home), "KIMI_CODE_HOME": str(kenv.kimi)}
    _hook("user-prompt-submit", _prompt("thanks"))  # records a (lightweight) turn for the session

    def run(payload):
        return subprocess.run(
            ["/bin/sh", str(shim), "hook", "pre-tool-use", "--agent", "kimi"],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=environ,
            timeout=60,
            check=False,
        )

    result = run(_bash("ls -la"))
    assert result.returncode == 0 and result.stdout == "" and not log.exists()
    result = run(_bash('hm --json timeline-write "x"'))
    assert result.returncode == 0 and result.stdout == "", result.stderr
    assert log.read_text().count("start") == 1
    state = json.loads((hook_state_dir("kimi") / "session_k1.json").read_text())
    assert state["current"]["ran"]["timeline"] is True


# ── doctor ───────────────────────────────────────────────────────────────────


def _healthy(api_mock):
    api_mock.get(f"{API}/health").mock(return_value=httpx.Response(200, text="ok"))
    api_mock.get(f"{API}/api/v1/memory/overview").mock(return_value=httpx.Response(200, json={"total_nodes": 7}))


def _fake_kimi(kenv, *, valid: bool) -> Path:
    log = kenv.tmp / "kimi-argv.log"
    script = kenv.tmp / "bin" / "kimi"
    output = "All checked config files are valid." if valid else "ERROR hooks[0]: Unrecognized key"
    script.write_text(f'#!/bin/sh\necho "$*" >> "{log}"\necho "{output}"\nexit {0 if valid else 1}\n')
    script.chmod(0o755)
    return log


def test_doctor_healthy_kimi_install(kenv, api_mock):
    _healthy(api_mock)
    log = _fake_kimi(kenv, valid=True)
    installer.install("kimi", "user", cwd=kenv.tmp)
    checks = {c.name: c for c in doctor.run(kenv.tmp)}
    label = "kimi (user)"
    assert checks[f"{label} hooks"].status == "pass"
    assert checks[f"{label} kimi config validation"].status == "pass"
    assert log.read_text().strip() == f"doctor config {kenv.kimi / 'config.toml'}"
    assert checks[f"{label} hook shim"].status == "pass"
    assert checks[f"{label} hook self-test"].status == "pass"
    assert checks[f"{label} SKILL.md"].status == "pass"
    assert checks[f"{label} instructions"].status == "pass"
    assert not (hook_state_dir("kimi")).exists()  # the self-test records no turn


def test_doctor_flags_missing_hooks_invalid_config_and_mcp(kenv, api_mock):
    _healthy(api_mock)
    _fake_kimi(kenv, valid=False)
    installer.install("kimi", "user", cwd=kenv.tmp)
    path = kenv.kimi / "config.toml"
    stop = next(h for h in _ours(_config(kenv)["hooks"]) if h["event"] == "Stop")["command"]
    path.write_text(kimi.without_hooks(path.read_text(), {stop}, path)[0])
    (kenv.kimi / "mcp.json").write_text(json.dumps({"mcpServers": {"hm": {"url": "https://api.hypermemory.io/mcp"}}}))
    result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 1
    assert "FAIL  kimi (user) hooks: missing from" in result.output and "Stop" in result.output
    assert "FAIL  kimi (user) kimi config validation" in result.output
    assert "WARN  kimi (user) mcp" in result.output


def test_doctor_without_kimi_on_path_skips_validation(kenv, api_mock, monkeypatch):
    _healthy(api_mock)
    installer.install("kimi", "user", cwd=kenv.tmp)
    monkeypatch.setattr(kimi.shutil, "which", lambda _name: None)
    checks = {c.name: c for c in doctor.run(kenv.tmp)}
    assert checks["kimi (user) kimi config validation"].status == "skip"
