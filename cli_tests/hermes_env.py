"""Test doubles for `hm setup hermes`: a fake `hermes` CLI and a fake `hm` for the plugin.

Both are test fixtures. The fake `hermes` implements only the three commands setup and
doctor run (`config set memory.provider`, `memory status`, `hypermemory selftest`) with
the output format of hermes-agent 0.17.0, and logs every call. The fake `hm` logs its
argv and answers from a JSON spec, so the plugin's subprocess calls can be checked
against the real Typer app without touching an account.
"""

from __future__ import annotations

import importlib.util
import json
import stat
import sys
import types
from abc import ABC, abstractmethod
from pathlib import Path
from types import SimpleNamespace

import pytest

PLUGIN_SOURCE_DIR = Path(__file__).resolve().parent.parent / "hypermemory_cli" / "data" / "hermes_plugin"

FAKE_HERMES = r"""
import json, os, pathlib, re, sys

home = pathlib.Path(os.environ["HERMES_HOME"])
args = sys.argv[1:]
with open(os.environ["FAKE_HERMES_LOG"], "a") as log:
    log.write(json.dumps(args) + "\n")
config = home / "config.yaml"


def provider():
    text = config.read_text() if config.exists() else ""
    block = re.search(r"^memory:\n((?:[ \t].*\n?)*)", text, re.M)
    match = re.search(r"^  provider: *(.*)$", block.group(1), re.M) if block else None
    value = match.group(1).strip() if match else ""
    return "" if value in ("''", '""') else value


if args[:3] == ["config", "set", "memory.provider"]:
    if os.environ.get("FAKE_HERMES_FAIL"):
        print("Cannot set 'memory.provider': it is managed", file=sys.stderr)
        sys.exit(1)
    value = args[3] or "''"
    text = config.read_text() if config.exists() else ""
    lines = text.splitlines()
    if "memory:" in lines:
        start = lines.index("memory:")
        end = start + 1
        while end < len(lines) and lines[end].startswith((" ", "\t")):
            end += 1
        for i in range(start + 1, end):
            if lines[i].startswith("  provider:"):
                lines[i] = f"  provider: {value}"
                break
        else:
            lines.insert(start + 1, f"  provider: {value}")
    else:
        lines += ["memory:", f"  provider: {value}"]
    config.write_text("\n".join(lines) + "\n")
    print(f"Set memory.provider = {args[3]} in {config}")
elif args[:2] == ["memory", "status"]:
    name = provider()
    print("\nMemory status\n" + "-" * 40)
    print("  Built-in:  always active")
    print(f"  Provider:  {name or '(none — built-in only)'}")
    if name == "hypermemory" and (home / "plugins" / "hypermemory" / "__init__.py").exists():
        print("\n  Plugin:    installed ✓")
        print("  Status:    available ✓")
elif args[:2] == ["hypermemory", "selftest"]:
    if provider() != "hypermemory":
        print("(the words were sent to the model as a chat prompt)")
        sys.exit(0)
    print("Initializing...")
    print(json.dumps({"ok": True, "python": sys.executable, "hm_version": "2.1.0", "recall_results": 1}))
else:
    print(f"fake hermes: unsupported {args}", file=sys.stderr)
    sys.exit(2)
"""

FAKE_HM = r"""
import json, os, sys, time

args = sys.argv[1:]
with open(os.environ["FAKE_HM_LOG"], "a") as log:
    log.write(json.dumps(args) + "\n")
spec = json.loads(open(os.environ["FAKE_HM_SPEC"]).read())
command = args[1] if len(args) > 1 else ""
answer = spec.get(command, spec.get("*", {"stdout": {}}))
time.sleep(answer.get("sleep", 0))
if "stderr" in answer:
    sys.stderr.write(json.dumps(answer["stderr"]) + "\n")
if "stdout" in answer:
    sys.stdout.write(json.dumps(answer["stdout"]) + "\n")
if "raw" in answer:
    sys.stdout.write(answer["raw"])
sys.exit(answer.get("exit", 0))
"""


def _script(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def install_fake_hermes(env, monkeypatch) -> SimpleNamespace:
    """A Hermes home and a fake `hermes` first on PATH (the env fixture's bin dir)."""
    home = env.tmp / "hermes-home"
    home.mkdir()
    log = env.tmp / "hermes-argv.jsonl"
    _script(env.tmp / "bin" / "hermes", FAKE_HERMES)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("FAKE_HERMES_LOG", str(log))
    return SimpleNamespace(home=home, log=log)


def hermes_calls(log: Path) -> list[list[str]]:
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


class FakeHm:
    """A fake hm executable plus the settings.json that points the provider at it."""

    def __init__(self, tmp: Path, monkeypatch) -> None:
        self.path = _script(tmp / "fake-hm", FAKE_HM)
        self.log = tmp / "hm-argv.jsonl"
        self.spec_file = tmp / "hm-spec.json"
        self.settings = tmp / "settings.json"
        monkeypatch.setenv("FAKE_HM_LOG", str(self.log))
        monkeypatch.setenv("FAKE_HM_SPEC", str(self.spec_file))
        self.respond({})
        self.write_settings()

    def respond(self, spec: dict) -> None:
        self.spec_file.write_text(json.dumps(spec))

    def write_settings(self, **overrides) -> None:
        settings = {
            "hm_path": str(self.path),
            "hm_version": "test",
            "recall_timeout": 5.0,
            "write_timeout": 5.0,
            "flush_timeout": 10.0,
            "max_recall_results": 8,
            **overrides,
        }
        self.settings.write_text(json.dumps(settings))

    def calls(self) -> list[list[str]]:
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []


class _MemoryProvider(ABC):
    """The shape of hermes-agent's agent.memory_provider.MemoryProvider (abstract parts only)."""

    @property
    @abstractmethod
    def name(self) -> str: ...

    @abstractmethod
    def is_available(self) -> bool: ...

    @abstractmethod
    def initialize(self, session_id: str, **kwargs) -> None: ...

    @abstractmethod
    def get_tool_schemas(self) -> list: ...


@pytest.fixture
def plugin_module(monkeypatch):
    """The Hermes plugin module, imported with a stand-in for Hermes's MemoryProvider base class."""
    agent = types.ModuleType("agent")
    memory_provider = types.ModuleType("agent.memory_provider")
    memory_provider.MemoryProvider = _MemoryProvider
    agent.memory_provider = memory_provider
    monkeypatch.setitem(sys.modules, "agent", agent)
    monkeypatch.setitem(sys.modules, "agent.memory_provider", memory_provider)
    return load_plugin(PLUGIN_SOURCE_DIR / "__init__.py")


def load_plugin(path: Path, name: str = "hm_test_hermes_plugin"):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
