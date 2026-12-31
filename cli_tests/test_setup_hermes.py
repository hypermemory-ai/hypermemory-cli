"""hm setup / uninstall / doctor for Hermes, and the Hermes memory-provider plugin's lifecycle."""

# ruff: noqa: F811  (pytest fixtures are imported from setup_env and hermes_env)

from __future__ import annotations

import json
import time
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from hypermemory_cli.commands.tokens import validate_segments
from hypermemory_cli.main import app
from hypermemory_cli.setup import doctor, hermes, installer, manifest
from hypermemory_cli.setup.paths import SetupError

from .hermes_env import (  # noqa: F401  (fixtures)
    PLUGIN_SOURCE_DIR,
    FakeHm,
    hermes_calls,
    install_fake_hermes,
    load_plugin,
    plugin_module,
)
from .setup_env import API, api_mock, env, git_init, real_config_untouched  # noqa: F401  (fixtures)
from .test_setup_command_refs import command_table, problems

runner = CliRunner()


def _snapshot(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


@pytest.fixture
def hermes_env(env, monkeypatch):
    return install_fake_hermes(env, monkeypatch)


# ── memory.provider reader ───────────────────────────────────────────────────


class TestReadMemoryProvider:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("", ""),
            ("model:\n  provider: minimax\n", ""),
            ("memory:\n  memory_enabled: true\n", ""),
            ("memory:\n  memory_enabled: true\n  provider: honcho\n", "honcho"),
            ("memory:\n  provider: ''\n", ""),
            ('memory:\n  provider: "mem0"  # chosen\n', "mem0"),
            ("memory:\n  provider: null\n", ""),
            ("memory:\n  honcho:\n    provider: deep\n  provider: hypermemory\n", "hypermemory"),
            ("# top\nmodel:\n  provider: x\nmemory:\n\n  # note\n  provider: hindsight\nother: 1\n", "hindsight"),
            ("memory:\n  memory_enabled: true\nprovider: top-level\n", ""),
        ],
    )
    def test_block_style(self, tmp_path, text, expected):
        path = tmp_path / "config.yaml"
        path.write_text(text)
        assert hermes.read_memory_provider(path) == expected

    def test_missing_file_is_unset(self, tmp_path):
        assert hermes.read_memory_provider(tmp_path / "config.yaml") == ""

    @pytest.mark.parametrize("text", ["memory: {provider: honcho}\n", "memory:\n  provider: *ref\n"])
    def test_unreadable_syntax_is_an_error(self, tmp_path, text):
        path = tmp_path / "config.yaml"
        path.write_text(text)
        with pytest.raises(SetupError, match="hm cannot read"):
            hermes.read_memory_provider(path)


# ── setup / uninstall ────────────────────────────────────────────────────────


class TestInstall:
    def test_install_writes_plugin_skill_and_activates(self, env, api_mock, hermes_env):
        report = installer.install("hermes", "user", cwd=env.tmp)
        home = hermes_env.home
        plugin = home / "plugins" / "hypermemory"
        assert sorted(p.name for p in plugin.iterdir()) == ["__init__.py", "cli.py", "plugin.yaml", "settings.json"]
        assert (plugin / "__init__.py").read_text() == (PLUGIN_SOURCE_DIR / "__init__.py").read_text()
        assert "kind: exclusive" in (plugin / "plugin.yaml").read_text()
        settings = json.loads((plugin / "settings.json").read_text())
        assert Path(settings["hm_path"]).name == "hm" and Path(settings["hm_path"]).is_file()
        assert settings["recall_timeout"] == hermes.RECALL_TIMEOUT
        assert (home / "skills" / "hypermemory-cli" / "SKILL.md").read_text().startswith("---\nname: hypermemory-cli")
        assert hermes.read_memory_provider(home / "config.yaml") == "hypermemory"
        assert hermes_calls(hermes_env.log) == [["config", "set", "memory.provider", "hypermemory"]]
        entry = manifest.load()["installs"][f"hermes:user:{home}"]
        assert entry["provider"] == {
            "config_path": str(home / "config.yaml"),
            "changed": True,
            "previous": "",
            "created_file": True,
            "sha256_after": entry["provider"]["sha256_after"],
        }
        assert len(entry["files"]) == 5
        assert any("next Hermes session" in line for line in report.lines)

    def test_rerun_is_idempotent(self, env, api_mock, hermes_env):
        installer.install("hermes", "user", cwd=env.tmp)
        before = _snapshot(hermes_env.home)
        report = installer.install("hermes", "user", cwd=env.tmp)
        assert _snapshot(hermes_env.home) == before
        assert sum("(unchanged)" in line for line in report.lines) == 5
        assert any("already hypermemory" in line for line in report.lines)
        assert len(hermes_calls(hermes_env.log)) == 1

    def test_uninstall_restores_previous_provider_and_files_exactly(self, env, api_mock, hermes_env):
        home = hermes_env.home
        (home / "config.yaml").write_text("model:\n  default: m\nmemory:\n  memory_enabled: true\n  provider: honcho\n")
        (home / "skills" / "other").mkdir(parents=True)
        (home / "skills" / "other" / "SKILL.md").write_text("---\nname: other\n---\n")
        before = _snapshot(home)
        report = installer.install("hermes", "user", cwd=env.tmp)
        assert any("was 'honcho'" in w for w in report.warnings)
        # Hermes compiles the plugin when it imports it.
        cache = home / "plugins" / "hypermemory" / "__pycache__"
        cache.mkdir()
        (cache / "__init__.cpython-311.pyc").write_bytes(b"x")
        (cache / "cli.cpython-311.pyc").write_bytes(b"x")
        report = installer.uninstall("hermes", scope=None, cwd=env.tmp)
        assert _snapshot(home) == before
        assert not (home / "plugins").exists()
        assert (home / "skills" / "other" / "SKILL.md").exists()
        assert hermes_calls(hermes_env.log)[-1] == ["config", "set", "memory.provider", "honcho"]
        assert not manifest.manifest_path().exists()

    def test_uninstall_deletes_config_it_created_when_unchanged(self, env, api_mock, hermes_env):
        installer.install("hermes", "user", cwd=env.tmp)
        report = installer.uninstall("hermes", scope=None, cwd=env.tmp)
        assert not (hermes_env.home / "config.yaml").exists()
        assert any("created by hm setup, unchanged since" in line for line in report.lines)
        assert list(hermes_env.home.iterdir()) == []

    def test_uninstall_leaves_a_provider_the_user_changed(self, env, api_mock, hermes_env):
        installer.install("hermes", "user", cwd=env.tmp)
        (hermes_env.home / "config.yaml").write_text("memory:\n  provider: mem0\n")
        report = installer.uninstall("hermes", scope=None, cwd=env.tmp)
        assert hermes.read_memory_provider(hermes_env.home / "config.yaml") == "mem0"
        assert any("it changed after hm setup" in w for w in report.warnings)

    def test_uninstall_keeps_a_file_changed_after_setup(self, env, api_mock, hermes_env):
        installer.install("hermes", "user", cwd=env.tmp)
        skill = hermes_env.home / "skills" / "hypermemory-cli" / "SKILL.md"
        skill.write_text("edited by the agent")
        report = installer.uninstall("hermes", scope=None, cwd=env.tmp)
        assert skill.read_text() == "edited by the agent"
        assert any("changed after hm setup" in w for w in report.warnings)
        assert not (hermes_env.home / "plugins").exists()

    def test_dry_run_writes_nothing(self, env, api_mock, hermes_env):
        report = installer.install("hermes", "user", cwd=env.tmp, dry_run=True)
        assert list(hermes_env.home.iterdir()) == []
        assert hermes_calls(hermes_env.log) == []
        assert any("hermes config set" in line for line in report.lines)
        assert not manifest.manifest_path().exists()

    def test_refuses_a_plugin_it_did_not_write(self, env, api_mock, hermes_env):
        plugin = hermes_env.home / "plugins" / "hypermemory"
        plugin.mkdir(parents=True)
        (plugin / "__init__.py").write_text("# the old REST provider\n")
        with pytest.raises(SetupError, match="not written by hm setup"):
            installer.install("hermes", "user", cwd=env.tmp)
        assert (plugin / "__init__.py").read_text() == "# the old REST provider\n"

    def test_failed_activation_is_an_error(self, env, api_mock, hermes_env, monkeypatch):
        monkeypatch.setenv("FAKE_HERMES_FAIL", "1")
        with pytest.raises(SetupError, match=r"did not take effect.*managed"):
            installer.install("hermes", "user", cwd=env.tmp)

    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [({"scope": "project"}, "no project scope"), ({"scope": "user", "hooks": False}, "--no-hooks")],
    )
    def test_unsupported_options(self, env, api_mock, hermes_env, kwargs, message):
        scope = kwargs.pop("scope")
        with pytest.raises(SetupError, match=message):
            installer.install("hermes", scope, cwd=env.tmp, **kwargs)

    def test_requires_hermes_home_hermes_and_login(self, env, api_mock, hermes_env, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(env.tmp / "missing"))
        with pytest.raises(SetupError, match="does not exist"):
            installer.install("hermes", "user", cwd=env.tmp)
        monkeypatch.setenv("HERMES_HOME", str(hermes_env.home))
        monkeypatch.delenv("HYPERMEMORY_API_KEY")
        with pytest.raises(SetupError, match="hm login"):
            installer.install("hermes", "user", cwd=env.tmp)
        (env.tmp / "bin" / "hermes").unlink()
        monkeypatch.setenv("PATH", str(env.tmp / "bin"))
        with pytest.raises(SetupError, match="hermes is not on PATH"):
            installer.install("hermes", "user", cwd=env.tmp)


class TestCommands:
    def test_setup_and_uninstall_hermes(self, env, api_mock, hermes_env):
        result = runner.invoke(app, ["setup", "hermes", "--verbose"])
        assert result.exit_code == 0, result.output
        assert "== hermes (user scope)" in result.stdout
        result = runner.invoke(app, ["uninstall", "all", "--verbose"])
        assert result.exit_code == 0, result.output
        assert "== hermes" in result.stdout and "delete" in result.stdout
        assert not (hermes_env.home / "plugins").exists()

    def test_setup_all_includes_detected_hermes(self, env, api_mock, hermes_env):
        result = runner.invoke(app, ["setup", "all", "--dry-run"])
        assert result.exit_code == 0, result.output
        assert "== hermes (user scope) [dry run]" in result.stdout
        assert "detected: `hermes` on PATH" in result.stdout

    def test_project_scope_skips_hermes_under_all_and_fails_it_when_named(self, env, api_mock, hermes_env, monkeypatch):
        monkeypatch.chdir(git_init(env.tmp / "repo"))
        result = runner.invoke(app, ["setup", "all", "--scope", "project", "--dry-run"])
        assert result.exit_code == 0, result.output
        assert "== hermes: skipped (Hermes Agent supports only user scope" in result.stdout
        assert "== claude (project scope) [dry run]" in result.stdout
        result = runner.invoke(app, ["setup", "claude", "hermes", "--scope", "project", "--dry-run"])
        assert result.exit_code == 1, result.output
        assert "== claude (project scope) [dry run]" in result.stdout
        assert "hermes: Hermes Agent supports only user scope" in result.stderr
        assert "hermes  failed" in result.stdout and "claude  ok" in result.stdout

    def test_hook_runtime_rejects_hermes(self, env):
        assert runner.invoke(app, ["hook", "stop", "--agent", "hermes"]).exit_code != 0


# ── doctor ───────────────────────────────────────────────────────────────────


def _healthy(api_mock):
    api_mock.get(f"{API}/health").mock(return_value=httpx.Response(200, text="ok"))
    api_mock.get(f"{API}/api/v1/memory/overview").mock(return_value=httpx.Response(200, json={"total_nodes": 7}))


class TestDoctor:
    def test_healthy_install(self, env, api_mock, hermes_env):
        _healthy(api_mock)
        installer.install("hermes", "user", cwd=env.tmp)
        checks = {c.name: c for c in doctor.run(env.tmp)}
        label = f"hermes ({hermes_env.home})"
        for name in ("hypermemory/__init__.py", "hypermemory/settings.json", "hypermemory-cli/SKILL.md"):
            assert checks[f"{label} {name}"].status == "pass"
        assert checks[f"{label} hm path"].status == "pass"
        assert checks[f"{label} provider enabled"].status == "pass"
        assert checks[f"{label} provider self-test"].status == "pass"
        assert "recall returned 1 result" in checks[f"{label} provider self-test"].detail
        result = runner.invoke(app, ["doctor"])
        assert result.exit_code == 0, result.output

    def test_disabled_provider_fails_and_skips_the_self_test(self, env, api_mock, hermes_env):
        _healthy(api_mock)
        installer.install("hermes", "user", cwd=env.tmp)
        (hermes_env.home / "config.yaml").write_text("memory:\n  provider: ''\n")
        checks = {c.name: c for c in doctor.run(env.tmp)}
        label = f"hermes ({hermes_env.home})"
        assert checks[f"{label} provider enabled"].status == "fail"
        assert f"{label} provider self-test" not in checks
        assert ["hypermemory", "selftest", "--json"] not in hermes_calls(hermes_env.log)
        assert runner.invoke(app, ["doctor"]).exit_code == 1

    def test_missing_plugin_file_and_hm_path(self, env, api_mock, hermes_env, monkeypatch):
        _healthy(api_mock)
        installer.install("hermes", "user", cwd=env.tmp)
        plugin = hermes_env.home / "plugins" / "hypermemory"
        settings = json.loads((plugin / "settings.json").read_text())
        settings["hm_path"] = str(env.tmp / "gone" / "hm")
        (plugin / "settings.json").write_text(json.dumps(settings))
        (plugin / "cli.py").unlink()
        (env.tmp / "bin" / "hm").unlink()
        monkeypatch.setenv("PATH", str(env.tmp / "bin"))
        checks = {c.name: c for c in doctor.run(env.tmp)}
        label = f"hermes ({hermes_env.home})"
        assert checks[f"{label} hypermemory/cli.py"].status == "fail"
        assert checks[f"{label} hypermemory/settings.json"].status == "warn"
        assert checks[f"{label} hm path"].status == "fail"


# ── The plugin: recall before the turn, persistence after it ─────────────────


RECALL = {"results": [{"key": "decision_jwt", "node_type": "decision", "description": "We chose JWT for auth"}]}


@pytest.fixture
def fake_hm(tmp_path, monkeypatch):
    return FakeHm(tmp_path, monkeypatch)


def _provider(plugin_module, fake_hm, **init):
    provider = plugin_module.HyperMemoryProvider(settings_path=fake_hm.settings)
    provider.initialize("sess-1", **{"hermes_home": "", "platform": "cli", **init})
    return provider


def _assert_valid_hm_calls(calls):
    """Every argv names a real hm command and real options (positionals after `--` are data)."""
    table = command_table()
    options = [call[: call.index("--")] if "--" in call else call for call in calls]
    issues = [(call, problems(call, table)) for call in options if problems(call, table)]
    assert not issues, issues


class TestPluginRecall:
    def test_prefetch_recalls_the_message_and_caches_it(self, plugin_module, fake_hm):
        fake_hm.respond({"recall": {"stdout": RECALL}})
        provider = _provider(plugin_module, fake_hm)
        assert provider.is_available()
        block = provider.prefetch("How do we authenticate the API?")
        assert "- decision_jwt [decision]: We chose JWT for auth" in block
        assert provider.prefetch("How do we authenticate the API?") == block
        assert fake_hm.calls() == [["--json", "recall", "--max-results=8", "--", "How do we authenticate the API?"]]
        assert provider.prefetch("thanks") == ""
        assert len(fake_hm.calls()) == 1
        _assert_valid_hm_calls(fake_hm.calls())

    def test_query_starting_with_a_dash_stays_positional(self, plugin_module, fake_hm):
        fake_hm.respond({"recall": {"stdout": {"results": []}}})
        provider = _provider(plugin_module, fake_hm)
        assert "no matching memories" in provider.prefetch("--help me with deploys")
        assert fake_hm.calls()[0][-2:] == ["--", "--help me with deploys"]

    @pytest.mark.parametrize(
        ("answer", "expected"),
        [
            ({"exit": 3, "stderr": {"error": "no_credentials", "detail": "No credentials found"}}, "hm login"),
            ({"exit": 9, "stderr": {"error": "network", "detail": "connect failed"}}, "recall failed"),
            ({"exit": 0, "raw": "not json"}, "printed non-JSON output"),
            ({"exit": 0, "stdout": {"detail": "odd"}}, "without a results list"),
        ],
    )
    def test_prefetch_fails_open(self, plugin_module, fake_hm, answer, expected):
        fake_hm.respond({"recall": answer})
        provider = _provider(plugin_module, fake_hm)
        assert expected in provider.prefetch("Where do we deploy?")

    def test_prefetch_times_out(self, plugin_module, fake_hm):
        fake_hm.write_settings(recall_timeout=0.5)
        fake_hm.respond({"recall": {"sleep": 3, "stdout": RECALL}})
        provider = _provider(plugin_module, fake_hm)
        started = time.monotonic()
        assert "did not finish within 0.5s" in provider.prefetch("Where do we deploy?")
        assert time.monotonic() - started < 2.5

    def test_missing_hm_and_missing_settings(self, plugin_module, fake_hm, monkeypatch, tmp_path):
        fake_hm.write_settings(hm_path=str(tmp_path / "gone"))
        monkeypatch.setenv("PATH", str(tmp_path / "empty"))
        provider = _provider(plugin_module, fake_hm)
        assert not provider.is_available()
        assert "hm not found" in provider.prefetch("Where do we deploy?")
        lonely = plugin_module.HyperMemoryProvider(settings_path=tmp_path / "none.json")
        assert not lonely.is_available()
        lonely.initialize("s", hermes_home="")
        assert "rerun `hm setup hermes`" in lonely.prefetch("Where do we deploy?")

    def test_system_prompt_and_tools(self, plugin_module, fake_hm):
        provider = _provider(plugin_module, fake_hm)
        assert "Do not run those two commands yourself" in provider.system_prompt_block()
        names = [schema["name"] for schema in provider.get_tool_schemas()]
        assert names == [
            "hypermemory_recall",
            "hypermemory_store",
            "hypermemory_update",
            "hypermemory_relate",
            "hypermemory_find",
            "hypermemory_nodes",
            "hypermemory_timeline_write",
        ]


class TestPluginPersistence:
    MESSAGES = (
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "Fix the deploy script, password: hunter2"},
        {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "terminal", "arguments": "{}"}}]},
        {"role": "tool", "content": "ok"},
        {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "web_search", "arguments": "{}"}}]},
        {"role": "tool", "content": "ok"},
        {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "patch", "arguments": "{}"}}]},
        {"role": "assistant", "content": "Fixed it."},
    )

    def test_every_turn_writes_a_timeline_entry_and_a_token_report(self, plugin_module, fake_hm):
        provider = _provider(plugin_module, fake_hm)
        provider.on_turn_start(3, "Fix the deploy script")
        provider.sync_turn(
            "Fix the deploy script, password: hunter2", "Fixed it.", session_id="sess-1", messages=self.MESSAGES
        )
        provider.shutdown()
        calls = fake_hm.calls()
        assert [call[1] for call in calls] == ["timeline-write", "hm_tokens"]
        meta = json.loads(calls[0][2].split("=", 1)[1])
        assert meta == {
            "source": "hermes",
            "capture": "turn",
            "session_id": "sess-1",
            "turn_sequence": 3,
            "platform": "cli",
        }
        summary = calls[0][-1]
        assert summary.startswith("Hermes turn 3 (cli). User: Fix the deploy script")
        assert "hunter2" not in summary and "Tools: patch, terminal, web_search." in summary
        report = json.loads(calls[1][-1])
        assert report["ai_tool"] == "hermes" and report["session_id"] == "sess-1" and report["turn_sequence"] == 3
        assert report["measurement_quality"] == "self_estimated" and report["estimation_bias"] == "low"
        assert report["total_tokens"] == report["input_tokens"] + report["output_tokens"] > 0
        assert validate_segments(report["segments"]) == []
        assert sum(s["weight"] for s in report["segments"]) == 100
        assert {s["category"] for s in report["segments"]} == {"coding", "research"}
        _assert_valid_hm_calls(calls)

    def test_exact_usage_from_hermes_session_counters(self, plugin_module, fake_hm, monkeypatch):
        counters = iter(
            [
                {"input_tokens": 100, "output_tokens": 10, "cache_read_tokens": 50, "cache_write_tokens": 0,
                 "reasoning_tokens": 0, "model": "m1", "billing_provider": "anthropic"},
                {"input_tokens": 1300, "output_tokens": 90, "cache_read_tokens": 450, "cache_write_tokens": 20,
                 "reasoning_tokens": 5, "model": "m1", "billing_provider": "anthropic"},
            ]
        )  # fmt: skip
        monkeypatch.setattr(plugin_module, "session_usage", lambda *_args: next(counters))
        provider = _provider(plugin_module, fake_hm)
        provider.on_turn_start(1, "q")
        provider.sync_turn("What changed in the deploy?", "Nothing.", session_id="sess-1", messages=None)
        provider.shutdown()
        report = json.loads(fake_hm.calls()[1][-1])
        assert report["measurement_quality"] == "client_exact"
        assert (report["input_tokens"], report["output_tokens"], report["cache_tokens"]) == (1200, 80, 420)
        assert report["total_tokens"] == 1700 and report["reasoning_tokens"] == 5
        assert (report["model"], report["provider"]) == ("m1", "anthropic")
        assert report["segments"] == [{"category": "chatting", "weight": 100}]

    def test_sync_turn_never_blocks_the_agent(self, plugin_module, fake_hm):
        fake_hm.respond({"*": {"sleep": 1.0, "stdout": {}}})
        provider = _provider(plugin_module, fake_hm)
        started = time.monotonic()
        provider.sync_turn("Deploy the API to staging please", "Done.", session_id="sess-1")
        assert time.monotonic() - started < 0.5
        provider.shutdown()
        assert [call[1] for call in fake_hm.calls()] == ["timeline-write", "hm_tokens"]

    def test_write_failures_fail_open(self, plugin_module, fake_hm):
        fake_hm.respond({"*": {"exit": 8, "stderr": {"error": "server", "detail": "boom"}}})
        provider = _provider(plugin_module, fake_hm)
        provider.sync_turn("Deploy the API to staging please", "Done.", session_id="sess-1")
        provider.on_session_end([])
        assert [call[1] for call in fake_hm.calls()] == ["timeline-write", "hm_tokens", "timeline-write"]

    def test_lightweight_and_non_primary_turns_write_nothing(self, plugin_module, fake_hm):
        provider = _provider(plugin_module, fake_hm)
        provider.sync_turn("thanks", "You're welcome.", session_id="sess-1")
        cron = _provider(plugin_module, fake_hm, agent_context="cron")
        cron.sync_turn("Run the nightly report", "Report sent.", session_id="sess-2")
        cron.on_memory_write("add", "user", "Likes tea")
        cron.on_session_end([])
        provider.shutdown()
        assert fake_hm.calls() == []

    def test_session_end_records_and_flushes(self, plugin_module, fake_hm):
        provider = _provider(plugin_module, fake_hm)
        provider.sync_turn("Deploy the API to staging please", "Done.", session_id="sess-1")
        provider.on_session_end([])
        calls = fake_hm.calls()
        assert calls[-1][-1] == "Hermes session ended (1 turn recorded by this process, cli)."
        assert json.loads(calls[-1][2].split("=", 1)[1])["capture"] == "session_end"

    def test_mirrors_builtin_memory_writes(self, plugin_module, fake_hm):
        fake_hm.respond(
            {"nodes": {"stdout": {"count": 1, "missing": [], "nodes": {"user_profile": {}}}}, "forget": {"exit": 5}}
        )
        provider = _provider(plugin_module, fake_hm)
        provider.on_memory_write("add", "user", "Prefers concise answers")
        provider.on_memory_write("replace", "memory", "Deploys run on Hetzner", {"old_text": "Deploys run on AWS"})
        provider.on_memory_write("remove", "user", "Prefers concise answers")
        provider.shutdown()
        calls = fake_hm.calls()
        key = provider.memory_key("user", "Prefers concise answers")
        assert key.startswith("preference_hermes_user_")
        assert calls[0][1:] == ["nodes", "--no-relationships", "--no-duplicates", "--", "user_profile"]
        store = calls[1]
        assert store[1] == "store" and store[-2:] == [key, "Prefers concise answers"]
        assert json.loads(store[4].split("=", 1)[1])[0]["to_key"] == "user_profile"
        assert calls[2][1:] == ["forget", "--", provider.memory_key("memory", "Deploys run on AWS")]
        assert calls[3][1] == "store" and calls[3][-1] == "Deploys run on Hetzner"
        assert calls[4][1:] == ["forget", "--", key]
        assert len(calls) == 5  # user_profile is looked up once
        _assert_valid_hm_calls(calls)

    def test_mirror_without_user_profile_stores_without_relationship(self, plugin_module, fake_hm):
        fake_hm.respond({"nodes": {"stdout": {"count": 0, "missing": ["user_profile"], "nodes": {}}}})
        provider = _provider(plugin_module, fake_hm)
        provider.on_memory_write("add", "memory", "The repo uses uv")
        provider.shutdown()
        assert not any(arg.startswith("--rels=") for arg in fake_hm.calls()[1])


class TestPluginTools:
    CALLS = (
        ("hypermemory_recall", {"query": "auth decisions", "max_results": 3}),
        (
            "hypermemory_store",
            {
                "key": "decision_jwt",
                "description": "We chose JWT",
                "type": "decision",
                "data": {"date": "2026-10-09"},
                "relationships": [{"to_key": "project_api", "relationship": "the API authenticates with JWT"}],
            },
        ),
        ("hypermemory_update", {"key": "decision_jwt", "description": "JWT with rotation", "data": {"v": 2}}),
        ("hypermemory_relate", {"from_key": "a", "to_key": "b", "relationship": "a feeds b"}),
        ("hypermemory_find", {"key": "project_api", "depth": 2, "query": "auth", "max_nodes": 10}),
        ("hypermemory_nodes", {"keys": ["decision_jwt", "project_api"]}),
        ("hypermemory_timeline_write", {"summary": "Decided JWT", "meta": {"source": "test"}}),
    )

    def test_every_tool_runs_a_real_hm_command(self, plugin_module, fake_hm):
        fake_hm.respond({"*": {"stdout": {"ok": True}}})
        provider = _provider(plugin_module, fake_hm)
        for name, args in self.CALLS:
            assert json.loads(provider.handle_tool_call(name, args)) == {"ok": True}
        calls = fake_hm.calls()
        assert [call[1] for call in calls] == [
            "recall",
            "store",
            "update",
            "relate",
            "find",
            "nodes",
            "timeline-write",
        ]
        assert calls[1][-2:] == ["decision_jwt", "We chose JWT"]
        _assert_valid_hm_calls(calls)

    @pytest.mark.parametrize(
        ("name", "args", "error"),
        [
            ("hypermemory_recall", {}, "query is required"),
            ("hypermemory_store", {"key": "k", "description": "d", "data": "x"}, "data must be a JSON object"),
            ("hypermemory_update", {"key": "k"}, "at least one of"),
            ("hypermemory_find", {"key": "k", "depth": 0}, "positive integer"),
            ("hypermemory_nodes", {"keys": []}, "non-empty list"),
            ("hypermemory_forget", {"key": "k"}, "unknown HyperMemory tool"),
        ],
    )
    def test_bad_arguments_are_reported_not_run(self, plugin_module, fake_hm, name, args, error):
        provider = _provider(plugin_module, fake_hm)
        assert error in json.loads(provider.handle_tool_call(name, args))["error"]
        assert fake_hm.calls() == []

    def test_tool_failure_is_a_json_error(self, plugin_module, fake_hm):
        fake_hm.respond({"recall": {"exit": 3, "stderr": {"detail": "expired"}}})
        provider = _provider(plugin_module, fake_hm)
        result = json.loads(provider.handle_tool_call("hypermemory_recall", {"query": "x"}))
        assert result["kind"] == "auth" and "hm login" in result["error"]

    def test_self_test(self, plugin_module, fake_hm):
        fake_hm.respond({"version": {"stdout": {"version": "2.1.0"}}, "recall": {"stdout": RECALL}})
        provider = plugin_module.HyperMemoryProvider(settings_path=fake_hm.settings)
        result = provider.self_test()
        assert result["ok"] is True and result["hm_version"] == "2.1.0" and result["recall_results"] == 1
        _assert_valid_hm_calls(fake_hm.calls())


def test_installed_plugin_is_the_tested_plugin(env, api_mock, hermes_env, plugin_module, fake_hm):
    """The module setup installs loads and runs against its own settings.json."""
    installer.install("hermes", "user", cwd=env.tmp)
    installed = hermes_env.home / "plugins" / "hypermemory"
    module = load_plugin(installed / "__init__.py", name="hm_installed_hermes_plugin")
    assert installed / "settings.json" == module.SETTINGS_FILE
    provider = module.HyperMemoryProvider()
    assert provider.is_available()
    registered = []
    module.register(type("Ctx", (), {"register_memory_provider": lambda _self, p: registered.append(p)})())
    assert registered and registered[0].name == "hypermemory"
