"""Native Windows launcher and credential behavior."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from hypermemory_cli import config
from hypermemory_cli.errors import HyperMemoryError
from hypermemory_cli.setup import agents, content, doctor, fileops, installer, manifest, paths

pytestmark = pytest.mark.skipif(os.name != "nt", reason="native Windows behavior")


def test_launcher_runs_and_preserves_arguments(tmp_path):
    launcher = tmp_path / "path with spaces" / "hm-hook.py"
    fileops.atomic_write(launcher, content.shim_script(), mode=0o755)
    result = subprocess.run([sys.executable, str(launcher), "--version"], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert "2." in result.stdout
    assert doctor._shim_target(launcher) == sys.executable


def test_hook_layout_uses_native_launcher(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex with spaces"))
    lay = paths.layout("codex", "user")
    assert lay.shim.suffix == ".py"
    assert str(lay.shim.as_posix()) in lay.hook_command("stop")
    assert "/bin/sh" not in lay.hook_command("stop")


def test_windows_kimi_does_not_break_agent_discovery():
    spec = agents.get("kimi")
    assert isinstance(spec.home(), Path)
    assert "not supported" in spec.unsupported("user", hooks=True)


def test_windows_credential_fallback_requires_explicit_opt_in(monkeypatch):
    monkeypatch.setattr(config.credentials, "set_secrets", lambda values: False)
    with pytest.raises(HyperMemoryError, match="credential storage is unavailable"):
        config.save_config(api_key="test-key")
    assert not config.CONFIG_FILE.exists()
    monkeypatch.setenv("HYPERMEMORY_NO_KEYRING", "1")
    assert config.save_config(api_key="test-key") == "file"
    assert json.loads(config.CONFIG_FILE.read_text())["api_key"] == "test-key"


def test_owned_file_hash_matches_bytes_on_windows(tmp_path):
    path = tmp_path / "owned.txt"
    fileops.atomic_write(path, "line one\nline two\n")
    assert fileops.sha256_file(path) == fileops.sha256_text("line one\nline two\n")


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_install_launch_and_uninstall(agent, tmp_path, monkeypatch):
    home = tmp_path / "agent home with spaces"
    monkeypatch.setenv("CODEX_HOME" if agent == "codex" else "CLAUDE_CONFIG_DIR", str(home))
    monkeypatch.setenv("HYPERMEMORY_API_KEY", "test-key")
    monkeypatch.setenv("HYPERMEMORY_API_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("HYPERMEMORY_NO_KEYRING", "1")
    monkeypatch.setattr(installer, "_check_prerequisites", lambda *args: object())
    monkeypatch.setattr(installer, "_skill_text", lambda *args, **kwargs: "test skill\n")
    monkeypatch.setattr(installer, "_trust_notes", lambda *args: None)
    installer.install(agent, "user", cwd=tmp_path)
    lay = paths.layout(agent, "user")
    assert lay.shim.exists()
    assert lay.hook_command("session-start") in str(json.loads(lay.hooks_file.read_text()))
    result = subprocess.run(
        lay.hook_command("session-start"), shell=True, input='{"session_id":"test"}',
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "hookSpecificOutput" in json.loads(result.stdout)
    entry = next(iter(manifest.load()["installs"].values()))
    report = installer.Report()
    installer._uninstall_entry(entry, report, dry_run=False)
    assert not lay.shim.exists()
    assert not report.warnings
