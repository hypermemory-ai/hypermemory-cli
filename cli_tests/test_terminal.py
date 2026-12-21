"""`hm` works by name in every new terminal: what a new shell finds, and repairing it."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import pytest

from hypermemory_cli.main import app
from hypermemory_cli.setup import program, terminal
from hypermemory_cli.setup.paths import SetupError

from .conftest import make_runner

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the installer is for macOS and Linux")
# The real functions; the `removals` fixture replaces them in the modules for every test.
real_find_all, real_search_path, real_files = program.find_all, terminal.search_path, terminal._startup_files


def _hm(directory: Path, python: str = sys.executable, body: str = "from hypermemory_cli.main import main") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    command = directory / "hm"
    command.write_text(f"#!{python}\n{body}\n")
    command.chmod(0o755)
    return command


@pytest.fixture
def computer(tmp_path, monkeypatch):
    """A home whose new terminals run /bin/sh and read ~/.profile, and an hm in a folder they do not search."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SHELL", "/bin/bash" if Path("/bin/bash").exists() else "/bin/sh")
    monkeypatch.setattr(program, "find_all", real_find_all)
    monkeypatch.setattr(terminal, "search_path", real_search_path)
    monkeypatch.setattr(terminal, "_startup_files", real_files)
    _hm(home / "tools")
    return home


def _older(computer: Path, monkeypatch) -> Path:
    """An older copy in a folder that new terminals search."""
    older = _hm(computer / "older", python="/older/python")
    (computer / ".bash_profile").write_text(f'export PATH="{older.parent}:$PATH"\n')
    described = program.Copy("/older/python", "2.2.0", computer / "older-prefix", editable=False, pip=True)
    monkeypatch.setattr(program, "describe", lambda python: described if python == "/older/python" else None)
    return older


def test_a_folder_no_terminal_searches_is_added(computer):
    lines = terminal.ensure(computer / "tools")
    assert "added its folder" in lines[-1]
    assert terminal._is(shutil.which("hm", path=terminal.search_path()), computer / "tools" / "hm")
    # A second run has nothing to do, and uninstall leaves no trace.
    assert terminal.ensure(computer / "tools") == ["ok       new terminals find hm"]
    assert terminal.restore()
    assert not (computer / ".bashrc").exists() and not (computer / ".bash_profile").exists()


def test_the_persons_own_lines_survive(computer):
    profile = computer / ".bash_profile"
    profile.write_text("export EDITOR=vi\n")
    terminal.ensure(computer / "tools")
    assert profile.read_text().startswith("export EDITOR=vi\n\n# >>> HyperMemory")
    terminal.restore()
    assert profile.read_text() == "export EDITOR=vi\n"


def test_a_linked_startup_file_stays_a_link(computer):
    (computer / "dotfiles").mkdir()
    (computer / "dotfiles" / "bashrc").write_text("# mine\n")
    (computer / ".bashrc").symlink_to(computer / "dotfiles" / "bashrc")
    terminal.put_first(computer / "tools")
    assert (computer / ".bashrc").is_symlink() and "HyperMemory" in (computer / "dotfiles" / "bashrc").read_text()


def test_an_older_copy_found_first_is_removed(computer, monkeypatch, removals):
    older = _older(computer, monkeypatch)
    monkeypatch.setattr(program, "remove", lambda removal: (removals.append(removal), older.unlink()))
    lines = terminal.ensure(computer / "tools")
    assert lines[0] == f"removed  an older hm 2.2.0 at {older}"
    assert removals[0].command == ["/older/python", "-m", "pip", "uninstall", "--yes", "hypermemory-cli"]


def test_an_older_copy_that_cannot_go_comes_second(computer, monkeypatch):
    older = _older(computer, monkeypatch)

    def refuse(_):
        raise SetupError("managed by the system")

    monkeypatch.setattr(program, "remove", refuse)
    assert "new terminals find hm" in terminal.ensure(computer / "tools")[-1]
    assert older.exists()


def test_a_dead_command_of_ours_is_removed(computer, monkeypatch):
    older = _older(computer, monkeypatch)
    monkeypatch.setattr(program, "describe", lambda _python: None)
    assert "no longer works" in terminal.ensure(computer / "tools")[0]
    assert not older.exists()


def test_another_program_called_hm_is_never_touched(computer):
    other = _hm(computer / "other", python="/bin/sh", body="echo home manager")
    (computer / ".bash_profile").write_text(f'export PATH="{other.parent}:$PATH"\n')
    result = make_runner().invoke(app, ["terminal", str(computer / "tools")])
    assert result.exit_code == 1 and "also called hm" in result.stderr
    assert other.exists() and "HyperMemory" not in (computer / ".bash_profile").read_text()


def test_a_shell_that_does_not_answer_is_said(computer, monkeypatch):
    monkeypatch.setenv("SHELL", "/no/such/shell")
    assert "did not say" in terminal.ensure(computer / "tools")[0]


@pytest.mark.parametrize(
    ("shell", "files"), [("zsh", [".zshrc"]), ("fish", [".config/fish/conf.d/hypermemory.fish"]), ("sh", [".profile"])]
)
def test_each_shell_has_its_own_file(computer, monkeypatch, shell, files):
    monkeypatch.setenv("SHELL", f"/bin/{shell}")
    monkeypatch.delenv("ZDOTDIR", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    assert terminal._startup_files() == [computer / name for name in files]


def test_a_python_path_with_spaces_is_read(computer, monkeypatch):
    command = _hm(computer / "spaces")
    command.write_text(
        "#!/bin/sh\n'''exec' \"/a b/python\" \"$0\" \"$@\"\n' '''\nfrom hypermemory_cli.main import main\n"
    )
    asked = []
    monkeypatch.setattr(program, "describe", asked.append)
    program.find_all(str(command.parent))
    assert asked == ["/a b/python"]
