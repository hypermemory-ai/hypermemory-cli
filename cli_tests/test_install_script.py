"""install.sh: what it tells people whose computer lacks something, and the order of its steps."""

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
    for tool in ("sh", "head", "mktemp", "rm", "cat", "grep"):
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


def _uv_that_installs_hm(computer: Path, *, signed_in: bool = True, healthy: bool = True) -> Path:
    """A uv whose tool directory holds an hm that logs its calls."""
    tools = computer.parent / "tools"
    tools.mkdir()
    log = computer.parent / "calls.log"
    _command(
        tools,
        "hm",
        f'# hypermemory_cli\necho "hm $*" >> "{log}"\ncase "$1" in overview) exit {int(not signed_in)};; '
        f"doctor) exit {int(not healthy)};; version) echo hm 9.9.9;; esac",
    )
    _command(computer, "uv", f'echo "uv $*" >> "{log}"\ncase "$*" in "tool dir --bin") echo "{tools}";; esac')
    return log


def test_nothing_installed_says_what_to_install(computer):
    _command(computer, "curl", "exit 1")
    result = _run(computer)
    assert result.returncode == 1
    assert "no Python found, so hm gets one of its own" in result.stdout
    assert "curl -LsSf https://astral.sh/uv/install.sh | sh" in result.stderr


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
    assert "This terminal does not find hm yet" in result.stdout  # hm's directory was not on PATH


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


@pytest.mark.parametrize(("arguments", "offered"), [("claude", True), ("--hm-only", False)])
def test_a_person_is_offered_the_cloud_setup_and_a_failure_there_is_no_failure_here(computer, arguments, offered):
    log = _uv_that_installs_hm(computer)
    hm = computer.parent / "tools" / "hm"
    hm.write_text(hm.read_text() + 'if [ "$1" = cloud ]; then exit 1; fi\n')
    on_a_terminal = "import os, pty, sys; sys.exit(os.waitstatus_to_exitcode(pty.spawn(sys.argv[1:])))"
    result = subprocess.run(
        [sys.executable, "-c", on_a_terminal, str(computer / "sh"), "-c", f'cat "{SCRIPT}" | sh -s -- {arguments}'],
        env={"PATH": str(computer), "HOME": str(computer.parent)},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout
    calls = log.read_text().splitlines()
    assert ("hm cloud setup --offer" in calls) is offered
    assert (b"tries again" in result.stdout) is offered
    assert calls[-1] == "hm next-steps"


def test_a_failed_check_is_not_called_set_up(computer):
    _uv_that_installs_hm(computer, healthy=False)
    result = _run(computer)
    assert result.returncode == 1 and "marked FAIL" in result.stderr
    assert "HyperMemory is set up." not in result.stdout


def test_setup_questions_are_answered_at_the_terminal_when_the_script_is_piped(computer):
    """`curl ... | sh`: the script fills stdin, so the answer has to come from the terminal."""
    log = _uv_that_installs_hm(computer)
    hm = computer.parent / "tools" / "hm"
    hm.write_text(hm.read_text() + f'if [ "$1" = setup ]; then read -r answer; echo "answer: $answer" >> "{log}"; fi\n')
    # A Python of its own gives the script a terminal and types our input there.
    on_a_terminal = "import os, pty, sys; sys.exit(os.waitstatus_to_exitcode(pty.spawn(sys.argv[1:])))"
    result = subprocess.run(
        [sys.executable, "-c", on_a_terminal, str(computer / "sh"), "-c", f'cat "{SCRIPT}" | sh -s claude'],
        env={"PATH": str(computer), "HOME": str(computer.parent)},
        input=b"y\n",
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout
    assert "answer: y" in log.read_text()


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
    assert "uv tool install" in log.read_text() and "missing" not in result.stdout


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
    assert "updated hm 9.9.8 to hm 9.9.9" in result.stdout


def test_an_update_to_the_same_version_says_it_was_the_newest(computer):
    _uv_that_installs_hm(computer)
    result = _run(computer)
    assert result.returncode == 0, result.stderr
    assert "hm 9.9.9 is already the newest version" in result.stdout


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
    assert "ok       hm 9.9.9\n" in result.stdout and "newest" not in result.stdout
