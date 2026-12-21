"""Making `hm` work by name in every new terminal.

Where a terminal looks for commands depends on the shell's own start-up files, and on macOS the system
reorders that list. So this asks a new shell what it finds instead of assuming, and repairs that.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import program
from .fileops import atomic_write
from .paths import SetupError

TIMEOUT = 20
BEGIN = "# >>> HyperMemory: so that every terminal finds hm (`hm uninstall` removes this) >>>"
END = "# <<< HyperMemory <<<"


def _shell() -> str:
    return os.environ.get("SHELL") or "/bin/sh"


def search_path() -> str | None:
    """The directories a new terminal searches, in order; None when the shell does not answer."""
    kept = {name: os.environ[name] for name in ("HOME", "USER", "LOGNAME", "SHELL", "ZDOTDIR") if name in os.environ}
    start = {**kept, "TERM": "dumb", "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}
    # Into a file: something the start-up files leave running could keep a pipe open for ever.
    with tempfile.TemporaryFile("w+", errors="replace") as output:
        try:
            subprocess.run(
                [_shell(), "-l", "-i", "-c", "/usr/bin/env"],
                env=start,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.DEVNULL,
                timeout=TIMEOUT,
                start_new_session=True,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        output.seek(0)
        found = [line[5:].rstrip("\n") for line in output if line.startswith("PATH=")]
    return found[-1] if found else None


def _startup_files() -> list[Path]:
    """The files the person's shell reads last, where a change of PATH has the final say."""
    home, shell = Path.home(), Path(_shell()).name
    if shell == "zsh":
        return [Path(os.environ.get("ZDOTDIR") or home) / ".zshrc"]
    if shell == "fish":
        config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
        return [config / "fish" / "conf.d" / "hypermemory.fish"]
    if shell == "bash":
        # A login shell reads only the first of these that exists; other terminals read .bashrc.
        login = [home / name for name in (".bash_profile", ".bash_login", ".profile")]
        return [home / ".bashrc", next((path for path in login if path.exists()), login[0])]
    return [home / ".profile"]


def _without_block(text: str) -> str:
    start, end = text.find(BEGIN), text.find(END)
    if start < 0 or end < start:
        return text
    before, after = text[:start].rstrip("\n"), text[end + len(END) :].lstrip("\n")
    return (before + "\n" if before else "") + after


def put_first(directory: Path) -> list[Path]:
    """Make new terminals look in `directory` first; returns the files changed."""
    quoted = shlex.quote(str(directory))
    line = f"set -gx PATH {quoted} $PATH" if Path(_shell()).name == "fish" else f'export PATH={quoted}:"$PATH"'
    files = _startup_files()
    for path in files:
        text = _without_block(path.read_text(encoding="utf-8")) if path.exists() else ""
        gap = "\n" if text.strip() else ""
        # resolve(): a start-up file is often a link into a dotfiles folder, which stays a link.
        atomic_write(path.resolve(), f"{text}{gap}{BEGIN}\n{line}\n{END}\n")
    return files


def restore() -> list[Path]:
    """Take our lines out of the start-up files again; returns the files changed."""
    changed = []
    for path in _startup_files():
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        rest = _without_block(text)
        if rest == text:
            continue
        if rest.strip():
            atomic_write(path.resolve(), rest)
        else:
            path.resolve().unlink()
        changed.append(path)
    return changed


def _is(found: str | None, command: Path) -> bool:
    return found is not None and Path(found).resolve() == command.resolve()


def ensure(directory: Path) -> list[str]:
    """Make the hm in `directory` the one every new terminal finds; returns what was done, to show.

    Older copies of HyperMemory's hm are removed. Another program called hm is never touched.
    """
    command = directory / "hm"
    search = search_path()
    if search is None:
        return [f"note     {_shell()} did not say where it looks for commands; hm is at {command}"]
    removed, kept = program.remove_others(search)
    lines = [f"removed  an older {what}" for what in removed]
    if _is(shutil.which("hm", path=search), command):
        return [*lines, "ok       new terminals find hm"]
    other = next((found.command for found in program.find_all(search) if not found.ours), None)
    if other is not None:
        raise SetupError(
            f"another program on this computer is also called hm: {other}. HyperMemory needs that name, so rename or "
            "remove the other program, then run the installer again"
        )
    files = ", ".join(str(path) for path in put_first(directory))
    if not _is(shutil.which("hm", path=search_path() or ""), command):
        raise SetupError(
            f"new terminals still do not find {command}, although {files} now names its folder. "
            + ("Still there: " + "; ".join(kept) if kept else f"{_shell()} may not read that file")
        )
    return [*lines, f"ok       new terminals find hm (added its folder in {files})"]
