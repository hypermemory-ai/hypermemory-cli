"""Shared test isolation: no test may read or write the developer's real
keyring, config file, or credentials from the environment."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import keyring
import pytest
from keyring.backend import KeyringBackend
from keyring.errors import PasswordDeleteError
from typer.testing import CliRunner


def make_runner() -> CliRunner:
    """A CliRunner that captures stderr separately on every Click version
    (Click 8.1 mixes it into stdout unless told not to; 8.2+ never does)."""
    try:
        return CliRunner(mix_stderr=False)
    except TypeError:
        return CliRunner()


def load_contract(variable: str) -> Any:
    """The server contract file that environment variable `variable` names.

    The contract files belong to the HyperMemory server and are not part of this
    repository. Without the variable the calling test (or module) is skipped; a
    variable that names a missing file is an error, never a skip."""
    path = os.environ.get(variable)
    if not path:
        pytest.skip(f"needs the server contract; set {variable} to its path", allow_module_level=True)
    return json.loads(Path(path).read_text(encoding="utf-8"))


class MemoryKeyring(KeyringBackend):
    """An in-process keyring backend."""

    priority = 1

    def __init__(self) -> None:
        super().__init__()
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.store.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.store[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        if (service, username) not in self.store:
            raise PasswordDeleteError(username)
        del self.store[(service, username)]


@pytest.fixture(autouse=True)
def isolated_environment(tmp_path, monkeypatch):
    """Point config at a temp dir, swap in an in-memory keyring, clear env creds."""
    config_dir = tmp_path / "config" / "hypermemory"
    monkeypatch.setattr("hypermemory_cli.config.CONFIG_DIR", config_dir)
    monkeypatch.setattr("hypermemory_cli.config.CONFIG_FILE", config_dir / "config.json")
    for name in ("HYPERMEMORY_API_KEY", "HYPERMEMORY_API_URL", "HYPERMEMORY_NO_KEYRING"):
        monkeypatch.delenv(name, raising=False)
    previous = keyring.get_keyring()
    memory = MemoryKeyring()
    keyring.set_keyring(memory)
    try:
        yield memory
    finally:
        keyring.set_keyring(previous)


@pytest.fixture
def memory_keyring(isolated_environment):
    return isolated_environment


@pytest.fixture(autouse=True)
def removals(monkeypatch, tmp_path):
    """`hm uninstall` removes hm itself and cleans shell start-up files: no test may do that to the computer
    it runs on. Records the removals; the start-up files are those of a temporary home."""
    from hypermemory_cli.setup import program, terminal, windows_lifecycle

    calls: list[program.Removal] = []
    running = program.Copy("python", "9.9.9", tmp_path / "hypermemory-cli", editable=False, pip=True)
    monkeypatch.setattr(program, "running", lambda: running)
    monkeypatch.setattr(program, "remove", calls.append)
    monkeypatch.setattr(program, "find_all", lambda _search: [])
    monkeypatch.setattr(windows_lifecycle, "start", lambda *args, **kwargs: tmp_path / "lifecycle.log")
    monkeypatch.setattr(terminal, "search_path", lambda: None)
    monkeypatch.setattr(terminal, "_startup_files", lambda: [tmp_path / "startup"])
    return calls
