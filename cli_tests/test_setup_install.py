"""hm setup / hm uninstall: merges preserve foreign content and uninstall reverses setup exactly."""

# ruff: noqa: F811  (pytest fixtures are imported from setup_env)

from __future__ import annotations

import copy
import json
import os
import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hypermemory_cli.main import app
from hypermemory_cli.setup import content, fileops, installer, skill
from hypermemory_cli.setup.paths import SetupError, layout

from .setup_env import (  # noqa: F401  (fixtures)
    API,
    GRAFT_CLAUDE_SETTINGS,
    GRAFT_CODEX_HOOKS,
    NEWER_SKILL_CONTENT,
    NEWER_SKILL_VERSION,
    SKILL_CONTENT,
    SKILL_VERSION,
    api_mock,
    env,
    git_init,
    newer_server_skill,
    read_json,
    real_config_untouched,
)

runner = CliRunner()


def _snapshot(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


# ── fileops ──────────────────────────────────────────────────────────────────


class TestHookMerge:
    def test_add_preserves_graft_and_is_idempotent(self):
        data = copy.deepcopy(GRAFT_CLAUDE_SETTINGS)
        group = content.hook_group("claude", "Stop", "/bin/sh x hook stop --agent claude")
        assert fileops.add_hook_group(data, "Stop", group, Path("s.json")) is True
        assert fileops.add_hook_group(data, "Stop", copy.deepcopy(group), Path("s.json")) is False
        assert data["hooks"]["Stop"][0] == GRAFT_CLAUDE_SETTINGS["hooks"]["Stop"][0]
        assert len(data["hooks"]["Stop"]) == 2
        assert data["permissions"] == GRAFT_CLAUDE_SETTINGS["permissions"]

    def test_remove_restores_original_structure(self):
        data = copy.deepcopy(GRAFT_CLAUDE_SETTINGS)
        for event in content.HOOK_EVENTS["claude"]:
            command = f"/bin/sh x hook {event} --agent claude"
            fileops.add_hook_group(data, event, content.hook_group("claude", event, command), Path("s.json"))
        for event in content.HOOK_EVENTS["claude"]:
            assert fileops.remove_hook_command(data, event, f"/bin/sh x hook {event} --agent claude")
        assert data == GRAFT_CLAUDE_SETTINGS

    def test_remove_keeps_foreign_handlers_in_a_shared_group(self):
        data = {
            "hooks": {
                "Stop": [{"hooks": [{"type": "command", "command": "mine"}, {"type": "command", "command": "theirs"}]}]
            }
        }
        assert fileops.remove_hook_command(data, "Stop", "mine")
        assert data == {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "theirs"}]}]}}

    def test_remove_drops_keys_it_emptied(self):
        data = {"model": "x", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "mine"}]}]}}
        assert fileops.remove_hook_command(data, "Stop", "mine")
        assert data == {"model": "x"}

    def test_broken_json_is_refused(self, tmp_path):
        path = tmp_path / "settings.json"
        path.write_text("{not json")
        with pytest.raises(SetupError, match="not valid JSON"):
            fileops.read_json_object(path)

    def test_codex_groups_carry_matcher_and_context_limit(self):
        group = content.hook_group("codex", "SessionStart", "cmd")
        assert group["matcher"] == "startup|resume|clear|compact"
        assert group["hooks"][0]["additionalContextLimit"] == content.CODEX_CONTEXT_LIMIT
        assert "additionalContextLimit" not in content.hook_group("codex", "Stop", "cmd")["hooks"][0]
        assert "matcher" not in content.hook_group("claude", "SessionStart", "cmd")


class TestMarkedBlock:
    def test_append_replace_remove_roundtrip(self):
        original = "# My rules\n\nBe nice.\n"
        once = fileops.with_block(original, "v1")
        assert once.startswith(original.rstrip("\n"))
        assert fileops.with_block(once, "v1") == once
        twice = fileops.with_block(once, "v2")
        assert "v2" in twice and "v1" not in twice and twice.count(fileops.BLOCK_BEGIN) == 1
        assert fileops.without_block(twice) == original

    def test_block_in_the_middle(self):
        text = f"top\n\n{fileops.BLOCK_BEGIN}\nx\n{fileops.BLOCK_END}\n\nbottom\n"
        assert fileops.without_block(text) == "top\n\nbottom\n"

    def test_unterminated_block_is_refused(self):
        with pytest.raises(SetupError, match="END marker"):
            fileops.with_block(f"{fileops.BLOCK_BEGIN}\nhalf", "x")


# ── install / uninstall ──────────────────────────────────────────────────────


class TestClaudeUser:
    def test_install_then_uninstall_restores_everything(self, env, api_mock):
        env.claude.mkdir()
        (env.claude / "settings.json").write_text(json.dumps(GRAFT_CLAUDE_SETTINGS, indent=2) + "\n")
        (env.claude / "CLAUDE.md").write_text("# Mine\n\nKeep this.\n")
        (env.claude / "agents").mkdir()
        (env.claude / "agents" / "other.md").write_text("other agent\n")
        before = _snapshot(env.claude)

        report = installer.install("claude", "user", cwd=env.tmp)
        assert any(f"skill   bundled skill v{SKILL_VERSION}" in line and "not newer" in line for line in report.lines)

        settings = read_json(env.claude / "settings.json")
        lay = layout("claude", "user")
        for event in content.HOOK_EVENTS["claude"]:
            commands = fileops.handler_commands(settings, event)
            assert lay.hook_command(content.EVENT_ARG[event]) in commands
        assert fileops.handler_commands(settings, "PostToolUse") == ['node "/x/graft-hooks.cjs" post-edit']
        assert 'node "/x/graft-hooks.cjs" stop' in fileops.handler_commands(settings, "Stop")
        # The writer's commands run without a prompt; the rule the user had is still there.
        assert settings["permissions"]["allow"] == ["Bash(git status)", *content.CLAUDE_ALLOW]
        assert settings["statusLine"] == GRAFT_CLAUDE_SETTINGS["statusLine"]

        assert (env.claude / "skills" / "hypermemory-cli" / "SKILL.md").read_text() == skill.bundled()["content"]
        writer = (env.claude / "agents" / "hypermemory-memory-writer.md").read_text()
        assert "name: hypermemory-memory-writer" in writer and "tools: Bash" in writer
        assert os.access(lay.shim, os.X_OK)
        claude_md = (env.claude / "CLAUDE.md").read_text()
        assert claude_md.startswith("# Mine\n\nKeep this.\n") and fileops.BLOCK_BEGIN in claude_md

        # Rerun is idempotent: no duplicate hooks, no rewritten files.
        after_first = _snapshot(env.claude)
        installer.install("claude", "user", cwd=env.tmp)
        assert _snapshot(env.claude) == after_first

        installer.uninstall("claude", scope=None, cwd=env.tmp)
        assert _snapshot(env.claude) == before
        assert not (env.claude / "hooks").exists()
        assert not (env.claude / "skills").exists()
        assert not (env.hm_dir / "setup-manifest.json").exists()
        assert not env.argv_log.exists(), "setup must not drive the claude or codex binaries"

    def test_install_into_empty_home_and_back(self, env, api_mock):
        installer.install("claude", "user", cwd=env.tmp)
        assert (env.claude / "settings.json").exists()
        installer.uninstall("claude", scope=None, cwd=env.tmp)
        assert not env.claude.exists() or not any(env.claude.rglob("*"))

    def test_user_edits_survive_uninstall(self, env, api_mock):
        installer.install("claude", "user", cwd=env.tmp)
        settings_path = env.claude / "settings.json"
        settings = read_json(settings_path)
        settings["model"] = "opus"
        settings_path.write_text(json.dumps(settings))
        skill = env.claude / "skills" / "hypermemory-cli" / "SKILL.md"
        skill.write_text("my edits\n")
        report = installer.uninstall("claude", scope=None, cwd=env.tmp)
        assert read_json(settings_path) == {"model": "opus"}
        assert skill.read_text() == "my edits\n"
        assert any("changed after hm setup" in warning for warning in report.warnings)

    def test_foreign_file_at_target_is_refused(self, env, api_mock):
        target = env.claude / "agents" / "hypermemory-memory-writer.md"
        target.parent.mkdir(parents=True)
        target.write_text("someone else's agent\n")
        with pytest.raises(SetupError, match="not written by hm setup"):
            installer.install("claude", "user", cwd=env.tmp)
        assert target.read_text() == "someone else's agent\n"

    def test_dry_run_writes_nothing(self, env, api_mock):
        report = installer.install("claude", "user", cwd=env.tmp, dry_run=True)
        assert report.lines[-1] == "dry run: nothing was written"
        assert not env.claude.exists()
        assert not env.hm_dir.exists()
        assert not api_mock.calls, "dry run must not call the API"

    def test_no_hooks_skips_hooks_only(self, env, api_mock):
        installer.install("claude", "user", cwd=env.tmp, hooks=False)
        assert not (env.claude / "settings.json").exists()
        assert not (env.claude / "hooks").exists()
        assert (env.claude / "agents" / "hypermemory-memory-writer.md").exists()

    def test_not_logged_in_is_a_clear_error(self, env, api_mock, monkeypatch):
        monkeypatch.delenv("HYPERMEMORY_API_KEY")
        with pytest.raises(SetupError, match="hm login"):
            installer.install("claude", "user", cwd=env.tmp)

    def test_hm_missing_from_path_is_refused_with_the_fix(self, env, api_mock):
        (env.tmp / "bin" / "hm").unlink()
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("PATH", "/usr/bin:/bin")
            with pytest.raises(SetupError, match="pipx ensurepath"):
                installer.install("claude", "user", cwd=env.tmp)
        assert not env.claude.exists()

    def test_missing_claude_code_is_pointed_out(self, env, api_mock):
        (env.tmp / "bin" / "claude").unlink()
        report = installer.install("claude", "user", cwd=env.tmp)
        assert any("no `claude` on PATH" in warning for warning in report.warnings)

    def test_uninstall_keeps_an_allow_rule_the_user_had(self, env, api_mock):
        env.claude.mkdir()
        mine = {"permissions": {"allow": ["Bash(hm recall *)"], "deny": ["Read(.env)"]}}
        (env.claude / "settings.json").write_text(json.dumps(mine))
        installer.install("claude", "user", cwd=env.tmp)
        installer.install("claude", "user", cwd=env.tmp)  # a rerun must not claim the user's rule
        assert read_json(env.claude / "settings.json")["permissions"]["allow"].count("Bash(hm recall *)") == 1
        installer.uninstall("claude", scope=None, cwd=env.tmp)
        assert read_json(env.claude / "settings.json") == mine

    def test_codex_gets_no_claude_rules(self, env, api_mock):
        installer.install("codex", "user", cwd=env.tmp)
        hooks = read_json(env.codex / "hooks.json")
        assert "permissions" not in hooks and "SubagentStop" not in hooks["hooks"]

    def test_default_claude_dir_without_env(self, env, api_mock, monkeypatch):
        monkeypatch.delenv("CLAUDE_CONFIG_DIR")
        installer.install("claude", "user", cwd=env.tmp)
        assert (env.home / ".claude" / "settings.json").exists()
        installer.uninstall("claude", scope="user", cwd=env.tmp)


class TestCodexUser:
    def test_install_then_uninstall_restores_hooks_json(self, env, api_mock):
        env.codex.mkdir()
        (env.codex / "hooks.json").write_text(json.dumps(GRAFT_CODEX_HOOKS, indent=2) + "\n")
        (env.codex / "config.toml").write_text('model = "gpt"\n\n[mcp_servers.graft]\ncommand = "graft"\n')
        (env.codex / "AGENTS.md").write_text("Global rules.\n")
        before = _snapshot(env.codex)

        report = installer.install("codex", "user", cwd=env.tmp)
        assert any("rules/hypermemory.rules" in line for line in report.lines)
        hooks = read_json(env.codex / "hooks.json")
        assert hooks["hooks"]["SessionStart"][0] == GRAFT_CODEX_HOOKS["hooks"]["SessionStart"][0]
        ours = hooks["hooks"]["SessionStart"][1]
        assert ours["matcher"] == "startup|resume|clear|compact"
        assert ours["hooks"][0]["command"] == layout("codex", "user").hook_command("session-start")
        assert "UserPromptSubmit" in hooks["hooks"]
        assert (env.codex / "skills" / "hypermemory-cli" / "SKILL.md").read_text() == skill.bundled()["content"]
        assert fileops.BLOCK_BEGIN in (env.codex / "AGENTS.md").read_text()
        assert (env.codex / "config.toml").read_bytes() == before["config.toml"], "config.toml is never edited"
        assert not (env.codex / "agents").exists()

        installer.uninstall("codex", scope=None, cwd=env.tmp)
        assert _snapshot(env.codex) == before

    def test_uninstall_one_agent_keeps_the_other(self, env, api_mock, newer_server_skill):
        installer.install("claude", "user", cwd=env.tmp)
        installer.install("codex", "user", cwd=env.tmp)
        installer.uninstall("codex", scope=None, cwd=env.tmp)
        assert (env.claude / "settings.json").exists()
        assert (env.hm_dir / "skill-cache" / "cli.json").exists()
        manifest = read_json(env.hm_dir / "setup-manifest.json")
        assert {entry["agent"] for entry in manifest["installs"].values()} == {"claude"}


class TestSkillSource:
    """setup installs the skill bundled with the CLI unless the server has a strictly newer one."""

    def _installed(self, env) -> str:
        return (env.claude / "skills" / "hypermemory-cli" / "SKILL.md").read_text()

    def test_bundled_skill_documents_this_cli(self):
        bundled = skill.bundled()
        assert bundled["source"] == "bundled" and re.fullmatch(r"\d+\.\d+\.\d+", bundled["version"])
        assert "hm tabular outline" in bundled["content"] and "hm ready" in bundled["content"]

    def test_same_version_server_skill_is_not_installed(self, env, api_mock):
        installer.install("claude", "user", cwd=env.tmp)
        assert self._installed(env) == skill.bundled()["content"]
        assert skill.bundled()["content"] != SKILL_CONTENT
        assert not (env.hm_dir / "skill-cache" / "cli.json").exists()

    def test_newer_server_skill_is_installed_and_cached(self, env, api_mock, newer_server_skill):
        report = installer.install("claude", "user", cwd=env.tmp)
        newer = f"server skill v{NEWER_SKILL_VERSION} is newer than bundled v{SKILL_VERSION}"
        assert any(newer in line for line in report.lines)
        assert self._installed(env) == NEWER_SKILL_CONTENT
        assert skill.load_cached()["version"] == NEWER_SKILL_VERSION

    def test_older_server_skill_drops_a_stale_cache(self, env, api_mock, monkeypatch):
        skill.save_cache({"name": "hypermemory-cli", "version": NEWER_SKILL_VERSION, "content": NEWER_SKILL_CONTENT})
        from . import setup_env

        monkeypatch.setitem(setup_env.SERVER_SKILL, "version", "0.6.0")
        installer.install("claude", "user", cwd=env.tmp)
        assert self._installed(env) == skill.bundled()["content"]
        assert skill.load_cached() is None

    def test_unreachable_server_installs_bundled_skill_with_warning(self, env):
        import httpx
        import respx

        with respx.mock() as mock:
            mock.post(f"{API}/api/v1/memory/skills").mock(side_effect=httpx.ConnectError("down"))
            report = installer.install("claude", "user", cwd=env.tmp)
        assert self._installed(env) == skill.bundled()["content"]
        assert any(f"installed the bundled skill v{SKILL_VERSION}" in warning for warning in report.warnings)

    def test_non_numeric_versions_never_win(self):
        assert skill.is_newer(NEWER_SKILL_VERSION, SKILL_VERSION)
        assert not skill.is_newer(SKILL_VERSION, SKILL_VERSION)
        assert not skill.is_newer("0.7.0", SKILL_VERSION)
        assert not skill.is_newer("latest", SKILL_VERSION)
        assert skill.is_newer("0.10.0", "0.9.9")


class TestProjectScope:
    def test_claude_project_paths_and_portable_command(self, env, api_mock, monkeypatch):
        repo = git_init(env.tmp / "repo")
        (repo / "CLAUDE.md").write_text("# Project\n")
        sub = repo / "src"
        sub.mkdir()
        before = _snapshot(repo)
        installer.install("claude", "project", cwd=sub)
        settings = read_json(repo / ".claude" / "settings.json")
        command = settings["hooks"]["Stop"][0]["hooks"][0]["command"]
        assert command == '/bin/sh "$CLAUDE_PROJECT_DIR/.claude/hooks/hypermemory/hm-hook.sh" hook stop --agent claude'
        assert (repo / ".claude" / "hooks" / "hypermemory" / "hm-hook.sh").exists()
        assert (repo / ".claude" / "skills" / "hypermemory-cli" / "SKILL.md").exists()
        assert fileops.BLOCK_BEGIN in (repo / "CLAUDE.md").read_text()
        assert not env.claude.exists(), "project scope must not touch the user config"
        installer.uninstall("claude", scope="project", cwd=repo)
        assert _snapshot(repo) == before

    def test_codex_project_paths(self, env, api_mock):
        repo = git_init(env.tmp / "repo")
        before = _snapshot(repo)
        installer.install("codex", "project", cwd=repo)
        assert (repo / ".codex" / "hooks.json").exists()
        assert (repo / ".agents" / "skills" / "hypermemory-cli" / "SKILL.md").exists()
        assert (repo / "AGENTS.md").exists()
        installer.uninstall("codex", scope=None, cwd=env.tmp)
        assert _snapshot(repo) == before

    def test_project_scope_outside_git_is_refused(self, env, api_mock):
        with pytest.raises(SetupError, match="not inside a git repository"):
            installer.install("claude", "project", cwd=env.tmp)


class TestCommands:
    def test_setup_all_dry_run(self, env, api_mock):
        result = runner.invoke(app, ["setup", "all", "--dry-run"])
        assert result.exit_code == 0, result.output
        assert "== claude (user scope) [dry run]" in result.stdout
        assert "== codex (user scope) [dry run]" in result.stdout
        assert not env.claude.exists() and not env.codex.exists()

    def test_setup_and_uninstall_commands(self, env, api_mock):
        result = runner.invoke(app, ["setup", "claude"])
        assert result.exit_code == 0, result.output
        assert result.stdout.splitlines()[-1].startswith("HyperMemory is set up in Claude Code.")
        assert len(result.stdout.splitlines()) <= 3
        result = runner.invoke(app, ["uninstall", "claude"])
        assert result.exit_code == 0, result.output
        assert "Removed from Claude Code." in result.stdout

    def test_uninstall_without_install(self, env):
        result = runner.invoke(app, ["uninstall", "codex"])
        assert result.exit_code == 0
        assert "Nothing to remove from Codex" in result.stdout

    def test_bad_target_and_scope(self, env):
        assert runner.invoke(app, ["setup", "cursor"]).exit_code != 0
        assert runner.invoke(app, ["setup", "claude", "--scope", "global"]).exit_code != 0

    def test_setup_error_exits_nonzero(self, env, api_mock, monkeypatch):
        monkeypatch.delenv("HYPERMEMORY_API_KEY")
        result = runner.invoke(app, ["setup", "codex"])
        assert result.exit_code == 1
