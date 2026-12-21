"""hm doctor with mocked HTTP and temp agent homes."""

# ruff: noqa: F811  (pytest fixtures are imported from setup_env)

from __future__ import annotations

import json

import httpx
from typer.testing import CliRunner

from hypermemory_cli.main import app
from hypermemory_cli.setup import doctor, installer
from hypermemory_cli.setup.paths import layout

from .setup_env import (  # noqa: F401  (fixtures)
    API,
    NEWER_SKILL_VERSION,
    SKILL_VERSION,
    api_mock,
    approve_codex_hooks,
    env,
    real_config_untouched,
)

runner = CliRunner()


def _healthy(api_mock):
    api_mock.get(f"{API}/health").mock(return_value=httpx.Response(200, text="ok"))
    api_mock.get(f"{API}/api/v1/memory/overview").mock(return_value=httpx.Response(200, json={"total_nodes": 42}))


def _by_name(checks):
    return {check.name: check for check in checks}


def test_healthy_claude_install(env, api_mock):
    _healthy(api_mock)
    installer.install("claude", "user", cwd=env.tmp)
    checks = _by_name(doctor.run(env.tmp))
    assert checks["api reachable"].status == "pass"
    assert checks["hm auth"].status == "pass" and "42 nodes" in checks["hm auth"].detail
    assert checks["skill"].status == "pass" and f"bundled skill v{SKILL_VERSION}" in checks["skill"].detail
    assert checks["claude (user) hooks"].status == "pass"
    assert checks["hm command"].status == "pass"
    assert checks["claude (user) permissions"].status == "pass"
    assert checks["claude (user) hook shim"].status == "pass"
    assert "baked hypermemory-cli" in checks["claude (user) hook shim"].detail
    assert checks["claude (user) hook self-test"].status == "pass"
    assert checks["claude (user) hypermemory-memory-writer.md"].status == "pass"
    assert checks["claude (user) SKILL.md"].status == "pass"
    assert checks["claude (user) instructions"].status == "pass"
    assert checks["codex"].status == "skip"
    assert checks["staging URLs"].status == "pass"
    result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 0, result.output
    assert "PASS  claude (user) hook self-test" in result.stdout


def test_json_output_and_fail_exit(env, api_mock):
    api_mock.get(f"{API}/health").mock(return_value=httpx.Response(200, text="ok"))
    api_mock.get(f"{API}/api/v1/memory/overview").mock(return_value=httpx.Response(401, json={"detail": "expired"}))
    result = runner.invoke(app, ["doctor", "--json"])
    assert result.exit_code == 1
    data = json.loads(result.stdout)
    assert data["ok"] is False
    auth = next(c for c in data["checks"] if c["name"] == "hm auth")
    assert auth["status"] == "fail" and "hm login" in auth["detail"]


def test_not_logged_in(env, monkeypatch):
    monkeypatch.delenv("HYPERMEMORY_API_KEY")
    checks = _by_name(doctor.run(env.tmp))
    assert checks["hm auth"].status == "fail"


def test_api_unreachable(env, api_mock):
    api_mock.get(f"{API}/health").mock(side_effect=httpx.ConnectError("no route"))
    api_mock.get(f"{API}/api/v1/memory/overview").mock(side_effect=httpx.ConnectError("no route"))
    checks = _by_name(doctor.run(env.tmp))
    assert checks["api reachable"].status == "fail"
    assert checks["hm auth"].status == "fail"


def test_removed_hook_and_missing_file_fail(env, api_mock):
    _healthy(api_mock)
    installer.install("claude", "user", cwd=env.tmp)
    settings_path = env.claude / "settings.json"
    settings = json.loads(settings_path.read_text())
    del settings["hooks"]["Stop"]
    settings_path.write_text(json.dumps(settings))
    (env.claude / "agents" / "hypermemory-memory-writer.md").unlink()
    checks = _by_name(doctor.run(env.tmp))
    assert checks["claude (user) hooks"].status == "fail" and "Stop" in checks["claude (user) hooks"].detail
    assert checks["claude (user) hypermemory-memory-writer.md"].status == "fail"
    assert runner.invoke(app, ["doctor"]).exit_code == 1


def test_setup_of_an_older_version_fails(env, api_mock):
    """A setup without the save check or the permissions must be found, not called healthy."""
    _healthy(api_mock)
    installer.install("claude", "user", cwd=env.tmp)
    settings_path = env.claude / "settings.json"
    settings = json.loads(settings_path.read_text())
    del settings["hooks"]["SubagentStop"], settings["permissions"]
    settings_path.write_text(json.dumps(settings))
    manifest_path = env.hm_dir / "setup-manifest.json"
    recorded = json.loads(manifest_path.read_text())
    for entry in recorded["installs"].values():
        del entry["hooks"]["commands"]["SubagentStop"], entry["hooks"]["allow"]
    manifest_path.write_text(json.dumps(recorded))
    checks = _by_name(doctor.run(env.tmp))
    assert checks["claude (user) hooks"].status == "fail" and "SubagentStop" in checks["claude (user) hooks"].detail
    assert checks["claude (user) permissions"].status == "fail"
    installer.install("claude", "user", cwd=env.tmp)  # the fix it names
    checks = _by_name(doctor.run(env.tmp))
    assert checks["claude (user) hooks"].status == checks["claude (user) permissions"].status == "pass"


def test_unresolvable_shim_fails(env, api_mock, monkeypatch):
    _healthy(api_mock)
    installer.install("codex", "user", cwd=env.tmp)
    shim = layout("codex", "user").shim
    shim.write_text(shim.read_text().replace("BAKED_PY=", "BAKED_PY=/nonexistent/python #", 1))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    checks = _by_name(doctor.run(env.tmp))
    assert checks["codex (user) hook shim"].status == "fail"


def test_codex_trust_state(env, api_mock):
    """Codex itself says whether it runs the hooks; a hook that changed has to be approved again."""
    _healthy(api_mock)
    installer.install("codex", "user", cwd=env.tmp)
    unknown = _by_name(doctor.run(env.tmp))["codex hook trust"]  # this Codex does not answer
    assert unknown.status == "warn" and "cannot tell" in unknown.detail
    approve_codex_hooks(env)
    assert _by_name(doctor.run(env.tmp))["codex hook trust"].status == "pass"
    path = layout("codex", "user").hooks_file
    path.write_text(path.read_text().replace("searching your memory", "something else"))
    changed = _by_name(doctor.run(env.tmp))["codex hook trust"]
    assert changed.status == "warn" and "UserPromptSubmit" in changed.detail and "Stop" not in changed.detail


def test_stage_urls_are_flagged(env, api_mock):
    _healthy(api_mock)
    env.codex.mkdir()
    (env.codex / "config.toml").write_text('[mcp_servers.old]\nurl = "https://stage.hypermemory.io/mcp"\n')
    check = _by_name(doctor.run(env.tmp))["staging URLs"]
    assert check.status == "warn"
    assert "config.toml:2" in check.detail


def test_stale_skill_file_warns(env, api_mock, monkeypatch):
    _healthy(api_mock)
    installer.install("claude", "user", cwd=env.tmp)
    # The server later publishes a newer skill: doctor caches it and flags the installed copy.
    from . import setup_env

    monkeypatch.setitem(setup_env.SERVER_SKILL, "version", setup_env.NEWER_SKILL_VERSION)
    monkeypatch.setitem(setup_env.SERVER_SKILL, "content", setup_env.NEWER_SKILL_CONTENT)
    checks = _by_name(doctor.run(env.tmp))
    assert f"server skill v{NEWER_SKILL_VERSION} is newer" in checks["skill"].detail
    assert checks["claude (user) skill version"].status == "warn"
    assert f"server skill v{NEWER_SKILL_VERSION}" in checks["claude (user) skill version"].detail


def test_skill_check_warns_when_server_unreachable(env, api_mock):
    _healthy(api_mock)
    api_mock.post(f"{API}/api/v1/memory/skills").mock(side_effect=httpx.ConnectError("down"))
    check = _by_name(doctor.run(env.tmp))["skill"]
    assert check.status == "warn" and f"using the bundled skill v{SKILL_VERSION}" in check.detail


def test_json_flag_before_the_command(env, api_mock):
    _healthy(api_mock)
    result = runner.invoke(app, ["--json", "doctor"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["ok"] is True
