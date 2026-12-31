"""install.sh: that it asks nothing and says little, the order of its steps, and what it says when one fails."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "install.sh"
# Folders outside the pretended computer, where the script would find the real computer's uv.
SHARED_FOLDERS = " /opt/homebrew/bin /usr/local/bin"
pytestmark = pytest.mark.skipif(os.name == "nt", reason="the script is for macOS and Linux")


def _command(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)


@pytest.fixture
def computer(tmp_path):
    """An empty computer: the commands in bin/ and the system's basic tools, without any Python."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("sh", "head", "mktemp", "rm", "cat", "grep", "env", "mkdir", "cp", "chmod"):
        for place in ("/bin", "/usr/bin"):
            if (Path(place) / tool).exists():
                (bin_dir / tool).symlink_to(Path(place) / tool)
                break
    _command(bin_dir, "uname", "echo Darwin")
    return bin_dir


def _run(computer: Path, *agents: str) -> subprocess.CompletedProcess:
    """Run the script with no terminal to ask at (its own session)."""
    text = SCRIPT.read_text()
    assert SHARED_FOLDERS in text
    script = computer.parent / "install.sh"
    script.write_text(text.replace(SHARED_FOLDERS, ""))
    return subprocess.run(
        [str(computer / "sh"), str(script), *agents],
        env={"PATH": str(computer), "HOME": str(computer.parent)},
        capture_output=True,
        text=True,
        timeout=30,
        start_new_session=True,
        check=False,
    )


def _run_at_a_terminal(computer: Path, *arguments: str) -> tuple[int, str]:
    """Run it as `curl ... | sh` does, with a person at the terminal who never types anything.

    A step that asks something would wait for ever, and the time limit fails the test.
    """
    text = SCRIPT.read_text().replace(SHARED_FOLDERS, "")
    script = computer.parent / "install.sh"
    script.write_text(text)
    on_a_terminal = (
        "import os, pty, sys; r, w = os.pipe(); os.dup2(r, 0); "
        "sys.exit(os.waitstatus_to_exitcode(pty.spawn(sys.argv[1:])))"
    )
    piped = f'cat "{script}" | sh -s -- {" ".join(arguments)}'
    result = subprocess.run(
        [sys.executable, "-c", on_a_terminal, str(computer / "sh"), "-c", piped],
        env={"PATH": str(computer), "HOME": str(computer.parent)},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return result.returncode, result.stdout


def _uv_that_installs_hm(computer: Path, *, signed_in: bool = True, healthy: bool = True) -> Path:
    """A uv whose tool directory holds an hm that logs its calls."""
    tools = computer.parent / "tools"
    tools.mkdir()
    log = computer.parent / "calls.log"
    _command(
        tools,
        "hm",
        f'# hypermemory_cli\necho "hm $*" >> "{log}"\ncase "$1" in overview) exit {int(not signed_in)};; '
        f"doctor) echo FAIL server; exit {int(not healthy)};; version) echo hm 9.9.9;; "
        "next-steps) echo HyperMemory works.;; esac",
    )
    _command(computer, "uv", f'echo "uv $*" >> "{log}"\ncase "$*" in "tool dir --bin") echo "{tools}";; esac')
    return log


def test_uv_is_installed_without_a_question(computer):
    """Running the installer is the yes. The download is a script that puts the pretended uv in place."""
    log = _uv_that_installs_hm(computer)
    (computer / "uv").rename(computer.parent / "uv.ready")
    local = computer.parent / ".local" / "bin"
    fetched = f"mkdir -p {local} && cp {computer.parent}/uv.ready {local}/uv && echo downloading uv 1.2.3"
    _command(computer, "curl", f'while [ "$1" != -o ]; do shift; done\necho "{fetched}" > "$2"')
    code, output = _run_at_a_terminal(computer)
    assert code == 0, output
    assert "Installed uv" in output and "1.2.3" not in output
    assert "uv tool install" in log.read_text()


def test_uv_that_cannot_be_downloaded_is_said(computer):
    _command(computer, "curl", "echo no route to host >&2; exit 6")
    result = _run(computer)
    assert result.returncode == 1
    assert "no route to host" in result.stderr and "uv could not be downloaded" in result.stderr


def test_without_curl_says_so(computer):
    result = _run(computer)
    assert result.returncode == 1 and "Install curl" in result.stderr


def test_windows_is_pointed_to_wsl(computer):
    (computer / "uname").unlink()
    _command(computer, "uname", "echo MINGW64_NT-10.0")
    result = _run(computer)
    assert result.returncode == 1 and "install WSL" in result.stderr


def test_installs_sets_up_and_checks(computer):
    log = _uv_that_installs_hm(computer)
    result = _run(computer, "claude", "codex")
    assert result.returncode == 0, result.stderr
    assert log.read_text().splitlines() == [
        "uv tool dir --bin",
        "hm version",  # the version already here
        "uv tool install --force --upgrade --reinstall-package hypermemory-cli --python >=3.10 hypermemory-cli",
        "uv tool update-shell",
        "hm version",
        f"hm terminal {computer.parent / 'tools'}",
        "hm overview",
        "hm setup claude codex",
        "hm doctor",
        "hm next-steps",  # last, so that nothing scrolls it away
    ]
    # The whole output: hm's directory was not on PATH, and nothing of what the tools print.
    assert result.stdout.splitlines() == [
        "Installing HyperMemory...",
        "You have the newest version, hm 9.9.9.",
        "The hm command works in every terminal you open from now on.",
        "HyperMemory works.",
    ]


def test_verbose_shows_what_every_step_prints(computer):
    log = _uv_that_installs_hm(computer)
    result = _run(computer, "--verbose", "claude")
    assert result.returncode == 0, result.stderr
    assert "FAIL server" in result.stdout  # the doctor's output, which is only shown when it fails
    assert "hm setup --verbose claude" in log.read_text()


def test_without_names_sets_up_every_agent(computer):
    log = _uv_that_installs_hm(computer)
    assert _run(computer).returncode == 0
    assert "hm setup all" in log.read_text()


def test_hm_only_leaves_the_agents_alone(computer):
    log = _uv_that_installs_hm(computer)
    result = _run(computer, "--hm-only")
    assert result.returncode == 0, result.stderr
    assert "hm setup" not in log.read_text() and "hm doctor" in log.read_text()


def test_nobody_to_sign_in_stops_before_the_agents(computer):
    log = _uv_that_installs_hm(computer, signed_in=False)
    result = _run(computer)
    assert result.returncode == 1 and "Run `hm login`" in result.stderr
    assert "hm setup" not in log.read_text()


@pytest.mark.skipif(not Path("/bin/dash").exists(), reason="needs dash, the sh of Debian and Ubuntu")
def test_dash_without_a_terminal_says_what_is_missing(computer):
    """dash ends a script at a redirection that fails; the script has to get past it and explain itself."""
    (computer / "sh").unlink()
    (computer / "sh").symlink_to("/bin/dash")
    log = _uv_that_installs_hm(computer, signed_in=False)
    result = _run(computer)
    assert result.returncode == 1 and "Run `hm login`" in result.stderr
    log.unlink()
    _command(computer.parent / "tools", "hm", f'# hypermemory_cli\necho "hm $*" >> "{log}"')
    result = _run(computer)
    assert result.returncode == 0, result.stderr
    assert "hm next-steps" in log.read_text()


@pytest.mark.parametrize(("arguments", "offered"), [(["claude"], True), (["--hm-only"], False)])
def test_the_cloud_setup_comes_after_the_check_and_its_failure_is_no_failure_here(computer, arguments, offered):
    log = _uv_that_installs_hm(computer)
    hm = computer.parent / "tools" / "hm"
    hm.write_text(hm.read_text() + '\nif [ "$1" = cloud ]; then exit 1; fi\n')
    code, output = _run_at_a_terminal(computer, *arguments)
    assert code == 0, output
    calls = log.read_text().splitlines()
    assert ("hm cloud setup --offer" in calls) is offered
    assert ("tries again" in output) is offered
    assert calls[-1] == ("hm next-steps" if offered else "hm doctor")


def test_only_the_sign_in_reads_the_terminal(computer):
    """`curl ... | sh`: the script fills stdin, and a step that read it would swallow the rest."""
    log = _uv_that_installs_hm(computer, signed_in=False)
    hm = computer.parent / "tools" / "hm"
    hm.write_text(hm.read_text() + f'\n[ -t 0 ] && echo "terminal: $1" >> "{log}"\nexit 0\n')
    code, output = _run_at_a_terminal(computer, "claude")
    assert code == 0, output
    assert [line for line in log.read_text().splitlines() if line.startswith("terminal")] == [
        "terminal: login",
        "terminal: cloud",
    ]


def test_no_installer_has_a_question_in_it():
    assert "read -r" not in SCRIPT.read_text()
    assert "Read-Host" not in SCRIPT.with_name("install.ps1").read_text()


def test_a_failed_check_is_not_called_set_up(computer):
    _uv_that_installs_hm(computer, healthy=False)
    result = _run(computer)
    assert result.returncode == 1 and "marked FAIL" in result.stderr
    assert "FAIL server" in result.stderr and "HyperMemory works." not in result.stdout


def test_a_download_that_breaks_off_runs_nothing(computer):
    log = _uv_that_installs_hm(computer)
    script = SCRIPT.read_text()
    for part in (script[: len(script) // 2], script[: script.rindex("main")]):
        subprocess.run(
            [str(computer / "sh")],
            input=part,
            env={"PATH": str(computer), "HOME": str(computer.parent)},
            capture_output=True,
            text=True,
            timeout=30,
            start_new_session=True,
            check=False,
        )
    assert not log.exists()


def test_uv_in_a_folder_the_terminal_does_not_search_is_used(computer):
    log = _uv_that_installs_hm(computer)
    local = computer.parent / ".local" / "bin"
    local.mkdir(parents=True)
    (computer / "uv").rename(local / "uv")
    result = _run(computer)
    assert result.returncode == 0, result.stderr
    assert "uv tool install" in log.read_text() and "Installed uv" not in result.stdout


def test_another_program_called_hm_is_not_overwritten(computer):
    log = _uv_that_installs_hm(computer)
    _command(computer.parent / "tools", "hm", "echo home manager")
    result = _run(computer)
    assert result.returncode == 1 and "another program is already called hm" in result.stderr
    assert "uv tool install" not in log.read_text()


def test_an_older_copy_from_pipx_goes_first(computer):
    log = _uv_that_installs_hm(computer)
    _command(computer, "pipx", f'echo "pipx $*" >> "{log}"\ncase "$1" in list) echo "hypermemory-cli 2.2.0";; esac')
    assert _run(computer).returncode == 0
    calls = log.read_text().splitlines()
    assert calls.index("pipx uninstall hypermemory-cli") < next(
        i for i, c in enumerate(calls) if "uv tool install" in c
    )


def test_an_update_says_which_version_it_installed(computer):
    _uv_that_installs_hm(computer)
    hm = computer.parent / "tools" / "hm"
    older = hm.read_text().replace("echo hm 9.9.9", "echo hm 9.9.8")
    hm.write_text(older)
    # uv puts the newest hm in place of the older one.
    newest = older.replace("echo hm 9.9.8", "echo hm 9.9.9")
    (computer / "uv").write_text(
        (computer / "uv").read_text()
        + f"\ncase \"$1 $2\" in \"tool install\") printf '%s' '{newest}' > '{hm}';; esac\n"
    )
    result = _run(computer)
    assert result.returncode == 0, result.stderr
    assert "Updated hm 9.9.8 to hm 9.9.9." in result.stdout


def test_an_update_to_the_same_version_says_it_was_the_newest(computer):
    _uv_that_installs_hm(computer)
    result = _run(computer)
    assert result.returncode == 0, result.stderr
    assert "You have the newest version, hm 9.9.9." in result.stdout


def test_a_first_install_names_the_version(computer):
    _uv_that_installs_hm(computer)
    hm = computer.parent / "tools" / "hm"
    # uv makes the first hm from a copy that is not in place yet.
    ready = computer.parent / "hm.ready"
    hm.rename(ready)
    (computer / "uv").write_text(
        (computer / "uv").read_text() + f"\ncase \"$1 $2\" in \"tool install\") /bin/mv '{ready}' '{hm}';; esac\n"
    )
    result = _run(computer)
    assert result.returncode == 0, result.stderr
    assert "Installed hm 9.9.9.\n" in result.stdout and "newest" not in result.stdout
