"""Native Windows launcher and credential behavior."""

import json
import importlib.util
import os
import shutil
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest
import httpx
import respx

from cli_tests.conftest import make_runner
from hypermemory_cli import __version__, config
from hypermemory_cli.errors import HyperMemoryError
from hypermemory_cli.main import app
from hypermemory_cli.setup import (
    agents, claude_plugin, codex_plugin, content, doctor, fileops, installer, manifest, openclaw, paths, program,
    update, windows_lifecycle,
)

pytestmark = pytest.mark.skipif(os.name != "nt", reason="native Windows behavior")
_real_lifecycle_start = windows_lifecycle.start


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


def test_installer_runs_login_after_failed_overview(tmp_path):
    source = (Path(__file__).resolve().parents[1] / "install.ps1").read_text(encoding="utf-8")
    source = source.replace("    $uv = Find-Uv\n", "    $uv = $env:ComSpec\n", 1)
    source = source.replace("    $scripts = (& $uv tool dir --bin | Out-String).Trim()", "    $global:LASTEXITCODE = 0\n    $scripts = $env:HM_TEST_DIR")
    source = source.replace("    $hm = Join-Path $scripts 'hm.exe'", "    $hm = Join-Path $scripts 'hm.cmd'")
    source = source.replace(
        "        Invoke-Checked $uv @('tool', 'install', '--force', '--upgrade', '--reinstall-package',\n"
        "            'hypermemory-cli', '--python', '>=3.10', 'hypermemory-cli')",
        "        Copy-Item -LiteralPath $env:HM_TEST_FAKE -Destination $hm",
    )
    source = source.replace("[Environment]::SetEnvironmentVariable('Path', $newPath, 'User')", "Write-Host 'PATH test'")
    script, fake, log = tmp_path / "install.ps1", tmp_path / "fake.cmd", tmp_path / "calls.txt"
    script.write_text(source, encoding="utf-8")
    fake.write_text(
        '@echo off\necho %1>>"%HM_TEST_LOG%"\n'
        'if "%1"=="overview" (echo not signed in 1>&2 & exit /b 3)\nexit /b 0\n', encoding="utf-8",
    )
    env = {**os.environ, "HM_TEST_DIR": str(tmp_path), "HM_TEST_FAKE": str(fake), "HM_TEST_LOG": str(log)}
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script), "-HmOnly"],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert log.read_text().splitlines() == ["overview", "login", "doctor", "next-steps"]


def test_claude_plugin_commands_find_windows_cmd(tmp_path, monkeypatch):
    command = tmp_path / "claude.cmd"
    command.write_text('@echo off\necho []\n', encoding="utf-8")
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ.get("PATH", ""))
    assert json.loads(claude_plugin._claude("plugin", "list", "--json", cwd=tmp_path)) == []


def test_existing_claude_and_codex_plugins_can_be_found_and_removed(tmp_path, monkeypatch):
    claude_home, codex_home = tmp_path / "claude", tmp_path / "codex"
    claude_home.mkdir()
    codex_home.mkdir()
    marker = claude_home / "plugin-installed"
    marker.write_text("yes")
    (tmp_path / "claude.cmd").write_text(
        '@echo off\n'
        'if "%1 %2"=="plugin list" (\n'
        ' if exist "%CLAUDE_CONFIG_DIR%\\plugin-installed" (echo [{"id":"hypermemory@market","scope":"user"}]) else (echo [])\n'
        ')\n'
        'if "%1 %2"=="plugin uninstall" del "%CLAUDE_CONFIG_DIR%\\plugin-installed"\n'
        'exit /b 0\n', encoding="utf-8",
    )
    (codex_home / "config.toml").write_text('[plugins."hypermemory@market"]\nenabled = true\n', encoding="utf-8")
    (tmp_path / "codex.cmd").write_text(
        '@echo off\nif "%1 %2"=="plugin remove" echo # removed>"%CODEX_HOME%\\config.toml"\nexit /b 0\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    claude = claude_plugin.find("user", tmp_path).existing
    codex = codex_plugin.find("user", tmp_path).existing
    assert len(claude) == len(codex) == 1
    claude_plugin.remove(claude[0])
    codex_plugin.remove(codex[0])
    assert not marker.exists()
    assert not codex_plugin.find("user", tmp_path).existing


def test_openclaw_finds_windows_executable_next_to_python(tmp_path, monkeypatch):
    executable = tmp_path / "hm.exe"
    executable.write_bytes(b"test")
    monkeypatch.setattr(openclaw.sys, "executable", str(tmp_path / "python.exe"))
    monkeypatch.setattr(openclaw.sys, "argv", ["setup"])
    monkeypatch.setattr(openclaw.shutil, "which", lambda name: None)
    assert openclaw.hm_executable() == executable


def test_openclaw_plugin_runs_windows_hm():
    node, hm = shutil.which("node"), shutil.which("hm")
    if not node or not hm:
        pytest.skip("Node and an installed hm executable are needed")
    plugin = Path(__file__).resolve().parents[1] / "hypermemory_cli/data/openclaw/hypermemory-cli/index.js"
    script = (
        f"import {{runHm}} from {json.dumps(plugin.as_uri())};\n"
        f"const result = await runHm({{hmPath: {json.dumps(hm)}}}, ['version'], 10000);\n"
        "console.log(JSON.stringify(result));\n"
    )
    result = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    assert output["ok"], output
    assert output["data"]["version"]


def test_hermes_provider_runs_windows_hm(monkeypatch):
    hm = shutil.which("hm")
    if not hm:
        pytest.skip("an installed hm executable is needed")
    agent = types.ModuleType("agent")
    provider = types.ModuleType("agent.memory_provider")
    provider.MemoryProvider = type("MemoryProvider", (), {})
    monkeypatch.setitem(sys.modules, "agent", agent)
    monkeypatch.setitem(sys.modules, "agent.memory_provider", provider)
    path = Path(__file__).resolve().parents[1] / "hypermemory_cli/data/hermes_plugin/__init__.py"
    spec = importlib.util.spec_from_file_location("hm_test_hermes", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.run_hm({"hm_path": hm}, ["version"], timeout=10)["version"]


def test_windows_credential_fallback_requires_explicit_opt_in(monkeypatch):
    monkeypatch.setattr(config.credentials, "set_secrets", lambda values: False)
    with pytest.raises(HyperMemoryError, match="credential storage is unavailable"):
        config.save_config(api_key="test-key")
    assert not config.CONFIG_FILE.exists()
    monkeypatch.setenv("HYPERMEMORY_NO_KEYRING", "1")
    assert config.save_config(api_key="test-key") == "file"
    assert json.loads(config.CONFIG_FILE.read_text())["api_key"] == "test-key"


@pytest.mark.parametrize(
    ("remove_command", "expected"),
    [
        (["python.exe", "-m", "pip", "uninstall", "--yes", "hypermemory-cli"],
         ["python.exe", "-m", "pip", "install", "--upgrade", "hypermemory-cli"]),
        (["uv.exe", "tool", "uninstall", "hypermemory-cli"],
         ["uv.exe", "tool", "upgrade", "--no-cache", "hypermemory-cli"]),
        (["pipx.exe", "uninstall", "hypermemory-cli"], ["pipx.exe", "upgrade", "hypermemory-cli"]),
    ],
)
def test_windows_update_uses_original_package_manager(monkeypatch, remove_command, expected):
    recorded = []
    monkeypatch.setattr(program, "running", lambda: types.SimpleNamespace(user_site=False))
    monkeypatch.setattr(program, "how_to_remove", lambda _: program.Removal(remove_command, {"TEST": "value"}))
    monkeypatch.setattr(windows_lifecycle, "start", lambda commands, env, update: recorded.append((commands, env)) or Path("log"))
    monkeypatch.setattr(update.shutil, "which", lambda name: "hm.exe")
    assert update.run_windows(["codex"]) == "log"
    assert recorded == [([expected, ["hm.exe", "setup", "codex"], ["hm.exe", "doctor"]], {"TEST": "value"})]


def test_windows_update_preserves_user_site(monkeypatch):
    recorded = []
    monkeypatch.setattr(program, "running", lambda: types.SimpleNamespace(user_site=True))
    monkeypatch.setattr(program, "how_to_remove", lambda _: program.Removal(["python.exe", "-m", "pip", "uninstall"]))
    monkeypatch.setattr(windows_lifecycle, "start", lambda commands, env, update: recorded.extend(commands) or Path("log"))
    update.run_windows(["--hm-only"])
    assert recorded == [["python.exe", "-m", "pip", "install", "--upgrade", "hypermemory-cli", "--user"]]


@pytest.mark.parametrize("latest", [__version__, "999.0.0", None])
def test_update_prints_immediate_current_version_message(monkeypatch, latest):
    monkeypatch.setattr(update, "pypi_latest_version", lambda: latest)
    monkeypatch.setattr(update, "arguments", lambda: ["--hm-only"])
    monkeypatch.setattr(update, "run_windows", lambda args: "test-log")
    result = make_runner().invoke(app, ["install", "--update"])
    assert result.exit_code == 0, result.output
    assert "Checking for HyperMemory updates..." in result.output
    assert ("already up to date on PyPI" in result.output) is (latest == __version__)


@respx.mock
def test_update_version_check_handles_success_and_unavailable_index():
    route = respx.get(update.PYPI_METADATA).mock(return_value=httpx.Response(200, json={"info": {"version": "2.3.12"}}))
    assert update.pypi_latest_version() == "2.3.12"
    route.mock(side_effect=httpx.ConnectError("offline"))
    assert update.pypi_latest_version() is None


def test_owned_file_hash_matches_bytes_on_windows(tmp_path):
    path = tmp_path / "owned.txt"
    fileops.atomic_write(path, "line one\nline two\n")
    assert fileops.sha256_file(path) == fileops.sha256_text("line one\nline two\n")


def test_interactive_updates_open_a_visible_console(monkeypatch):
    calls = []
    monkeypatch.setattr(windows_lifecycle.subprocess, "Popen", lambda args, **kwargs: calls.append((args, kwargs)))
    _real_lifecycle_start([["uv.exe", "tool", "upgrade", "hypermemory-cli"]], interactive=True, update=True)
    args, options = calls[0]
    assert "-NonInteractive" not in args
    assert options["creationflags"] == subprocess.CREATE_NEW_CONSOLE
    assert options["stdin"] is None and options["stdout"] is None


@pytest.mark.parametrize("exit_code", [0, 7])
def test_lifecycle_helper_runs_after_parent_exit(tmp_path, exit_code):
    child = tmp_path / "parent.py"
    marker = tmp_path / "result with spaces.txt"
    script = tmp_path / "operation.py"
    script.write_text(
        "import pathlib, sys\npathlib.Path(sys.argv[1]).write_text('ran')\nprint('diagnostic', file=sys.stderr)\nsys.exit(int(sys.argv[2]))\n",
        encoding="utf-8",
    )
    child.write_text(
        "from hypermemory_cli import config\n"
        "from hypermemory_cli.setup import windows_lifecycle\n"
        f"config.CONFIG_DIR = {str(tmp_path / 'config')!r}\n"
        f"windows_lifecycle.start([[{sys.executable!r}, {str(script)!r}, {str(marker)!r}, {str(exit_code)!r}]])\n",
        encoding="utf-8",
    )
    subprocess.run([sys.executable, str(child)], check=True, timeout=20)
    log = tmp_path / "config" / "windows-lifecycle.log"
    deadline = time.monotonic() + 30
    text = ""
    while time.monotonic() < deadline:
        if log.exists():
            try:
                text = log.read_text(encoding="utf-8-sig", errors="replace")
            except PermissionError:
                time.sleep(0.1)
                continue
            if "completed." in text or "failed:" in text:
                break
        time.sleep(0.1)
    assert marker.read_text() == "ran"
    assert ("completed." if exit_code == 0 else "failed:") in text


@pytest.mark.parametrize(("message", "current"), [("Nothing to upgrade", True), ("Updated hypermemory-cli", False)])
def test_windows_update_reports_when_already_current(tmp_path, message, current):
    child = tmp_path / "parent.py"
    child.write_text(
        "from hypermemory_cli import config\n"
        "from hypermemory_cli.setup import windows_lifecycle\n"
        f"config.CONFIG_DIR = {str(tmp_path / 'config')!r}\n"
        f"windows_lifecycle.start([[{sys.executable!r}, '-c', {('import sys; print(' + repr(message) + ', file=sys.stderr)')!r}]], update=True)\n",
        encoding="utf-8",
    )
    subprocess.run([sys.executable, str(child)], check=True, timeout=20)
    log = tmp_path / "config" / "windows-lifecycle.log"
    deadline = time.monotonic() + 30
    text = ""
    while time.monotonic() < deadline:
        if log.exists():
            try:
                text = log.read_text(encoding="utf-8-sig", errors="replace")
            except PermissionError:
                time.sleep(0.1)
                continue
            if "completed." in text or "failed:" in text:
                break
        time.sleep(0.1)
    assert "operation completed." in text
    assert ("HyperMemory CLI is already up to date." in text) is current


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
