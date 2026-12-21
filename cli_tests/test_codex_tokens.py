"""The Codex Stop hook reports the exact token usage that Codex logs, and the agent names only the split."""

# ruff: noqa: F811  (pytest fixtures are imported from setup_env)

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hypermemory_cli.main import app
from hypermemory_cli.setup import content, hooks, usage

from .conftest import load_contract
from .setup_env import API, api_mock, env, real_config_untouched  # noqa: F401  (fixtures)

runner = CliRunner()
TOKENS_URL = f"{API}/api/v1/memory/hm_tokens"
SESSION = "sess-codex"
CODING = [{"category": "coding", "weight": 70}, {"category": "memory", "weight": 30}]
COUNTS = ("input_tokens", "output_tokens", "cache_tokens", "reasoning_tokens")


class Rollout:
    """A Codex rollout file under construction, with times after the recorded prompt."""

    clock = datetime.now(timezone.utc)
    calls = 0

    def __init__(self, home: Path, thread: str = SESSION, session: str = SESSION, folder: str = "sessions") -> None:
        self.thread, self.session = thread, session
        self.path = home / ".codex" / folder / "2026" / "12" / "20" / f"rollout-2026-12-20T10-00-00-{thread}.jsonl"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.write("session_meta", {"id": thread, "session_id": session})

    def write(self, kind: str, payload: dict) -> None:
        Rollout.clock += timedelta(milliseconds=10)
        stamp = Rollout.clock.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        with self.path.open("a") as handle:
            handle.write(json.dumps({"timestamp": stamp, "type": kind, "payload": payload}) + "\n")

    def call(self, command: str | None = None, *, tokens=(100, 60, 7, 2), model="gpt-5.6-sol", session=None) -> None:
        """One model call: what it produced, then its usage, as Codex writes them."""
        Rollout.calls += 1
        if command is None:
            self.write("response_item", {"type": "message", "role": "assistant", "content": []})
        else:
            arguments = json.dumps({"cmd": command})
            self.write("response_item", {"type": "function_call", "name": "exec_command", "arguments": arguments})
        names = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")
        record = {
            "session_id": session or self.session,
            "thread_id": self.thread,
            "response_id": f"resp_{Rollout.calls}",
            "usage": dict(zip(names, tokens, strict=True)),
        }
        self.write("token_usage_record", {**record, **({"model": model} if model else {})})

    def turn(self, turn: str = "turn-1", model: str = "gpt-5.6-sol", **kwargs) -> None:
        """A whole turn that saved itself."""
        self.write("event_msg", {"type": "task_started", "turn_id": turn})
        self.write("turn_context", {"turn_id": turn, "model": model})
        self.call("hm --json timeline-write x", **kwargs)
        self.call("hm --json hm_tokens '{}'", **kwargs)
        self.call(**kwargs)


def _hook(event: str, **payload):
    stdin = json.dumps({"session_id": SESSION, "turn_id": "turn-1", **payload})
    result = runner.invoke(app, ["hook", event, "--agent", "codex"], input=stdin)
    assert result.exit_code == 0, result.output
    return result


def _stop(rollout: Rollout, turn: str = "turn-1"):
    return _hook("stop", transcript_path=str(rollout.path), turn_id=turn)


def _split(report: dict):
    return runner.invoke(app, ["--json", "hm_tokens", json.dumps(report)])


def _sent(route) -> list[dict]:
    return [json.loads(call.request.content) for call in route.calls]


@pytest.fixture
def rollout(env, api_mock, monkeypatch):
    """A Codex conversation whose first prompt the prompt hook has recorded."""
    monkeypatch.setattr(hooks, "CODEX_LOG_LAG_SECONDS", 0.0)
    _hook("user-prompt-submit", prompt="thanks")
    Rollout.clock = datetime.now(timezone.utc) + timedelta(seconds=1)
    return Rollout(env.home)


@pytest.fixture
def ledger(api_mock):
    return api_mock.post(TOKENS_URL).respond(json={"event_id": "evt-1", "duplicate": False})


def test_stop_reports_the_exact_counts_with_the_split_the_agent_named(rollout, ledger):
    answer = _split({"session_id": SESSION, "segments": CODING})
    assert answer.exit_code == 0 and json.loads(answer.stdout)["recorded"] is True
    assert not ledger.calls  # it waits for the counts
    rollout.turn()
    result = _stop(rollout)
    assert json.loads(result.stdout) == {} and result.stderr.strip() == ""
    [report] = _sent(ledger)
    # Codex counts the cache as input; hm_tokens takes the two apart.
    assert [report[name] for name in COUNTS] == [120, 21, 180, 6]
    assert (report["ai_tool"], report["provider"], report["model"]) == ("codex", "openai", "gpt-5.6-sol")
    assert report["measurement_quality"] == "client_exact" and report["cache_accounting"] == "separate"
    assert report["session_id"] == SESSION and report["segments"] == CODING


def test_reports_match_the_server_contract(rollout, ledger):
    """Every field is one hm_tokens takes, and every required one is there."""
    contract = load_contract("HM_MEMORY_CONTRACT")
    schema = next(tool for tool in contract["mcp"]["tools"] if tool["name"] == "hm_tokens")["input_schema"]
    rollout.turn()
    _stop(rollout)
    [report] = _sent(ledger)
    assert set(report) <= set(schema["properties"]) and set(schema["required"]) <= set(report)


def test_a_turn_is_counted_once_and_its_split_is_not_used_again(rollout, ledger):
    _split({"session_id": SESSION, "segments": CODING})
    rollout.turn()
    _stop(rollout)
    _hook("user-prompt-submit", prompt="thanks", turn_id="turn-2")
    rollout.call(tokens=(50, 10, 5, 0))
    _stop(rollout, "turn-2")
    first, second = _sent(ledger)
    assert [second[name] for name in COUNTS] == [40, 5, 10, 0]
    assert second["segments"] == usage.UNCLASSIFIED and second["turn_sequence"] > first["turn_sequence"]


def test_a_blocked_turn_is_counted_when_it_ends(rollout, ledger, monkeypatch):
    _hook("user-prompt-submit", prompt="Fix the deploy script please", turn_id="turn-2")
    rollout.write("turn_context", {"turn_id": "turn-2", "model": "gpt-5.6-sol"})
    rollout.call()
    blocked = json.loads(_stop(rollout, "turn-2").stdout)
    assert blocked["decision"] == "block" and not ledger.calls
    assert f'"session_id": "{SESSION}"' in blocked["reason"]
    hooks.keep_split(SESSION, CODING)
    monkeypatch.setenv("CODEX_THREAD_ID", SESSION)
    hooks.note_timeline_written()
    rollout.call()
    rollout.call()
    assert json.loads(_stop(rollout, "turn-2").stdout) == {}
    [report] = _sent(ledger)
    assert report["input_tokens"] == 120


def test_subagents_count_but_other_conversations_do_not(rollout, ledger, env):
    Rollout(env.home, thread="helper", folder="archived_sessions").call(model="gpt-5.6-mini", tokens=(10, 4, 3, 1))
    Rollout(env.home, thread="stranger", session="stranger").call()
    old = Rollout(env.home, thread="long-ago")
    os.utime(old.path, (1, 1))
    old.path.chmod(0)  # it would fail if it were opened
    rollout.call(session="the-one-it-was-forked-from")
    rollout.turn()
    _stop(rollout)
    mini, sol = _sent(ledger)
    assert (mini["model"], [mini[name] for name in COUNTS]) == ("gpt-5.6-mini", [6, 3, 4, 1])
    assert (sol["model"], sol["input_tokens"]) == ("gpt-5.6-sol", 120)


def test_the_model_comes_from_the_turn_when_the_record_has_none(rollout, ledger):
    """Codex before 0.175 does not name it in the record."""
    rollout.write("turn_context", {"turn_id": "turn-1", "model": "gpt-5.5"})
    rollout.call(model=None)
    _stop(rollout)
    assert [report["model"] for report in _sent(ledger)] == ["gpt-5.5"]


def test_a_codex_that_logs_no_usage_is_said_so(rollout, ledger):
    rollout.write("event_msg", {"type": "token_count", "info": None})
    result = _stop(rollout)
    assert "Codex before 0.155" in result.stderr and not ledger.calls


def test_the_hook_waits_for_the_usage_of_the_last_call(rollout, ledger, monkeypatch):
    """Codex may still be writing its log when the hook starts."""
    monkeypatch.setattr(hooks, "CODEX_LOG_LAG_SECONDS", 5.0)
    rollout.write("turn_context", {"turn_id": "turn-1", "model": "gpt-5.6-sol"})
    rollout.write("response_item", {"type": "message", "role": "user", "content": []})
    monkeypatch.setattr(hooks.time, "sleep", lambda _seconds: rollout.call())
    _stop(rollout)
    assert _sent(ledger)[0]["output_tokens"] == 7


def test_estimates_of_a_counted_session_are_not_sent(rollout, ledger):
    """What an AGENTS.md block of an older `hm setup`, or the skill, still asks for."""
    report = {
        "ai_tool": "codex",
        "provider": "openai",
        "model": "gpt-5.6-sol",
        "session_id": SESSION,
        "turn_sequence": 1,
        "measurement_quality": "self_estimated",
        "input_tokens": 2000,
        "segments": CODING,
    }
    assert _split(report).exit_code == 0 and not ledger.calls
    for change in ({"session_id": "another"}, {"measurement_quality": "client_exact"}):
        assert _split({**report, **change}).exit_code == 0
    assert len(ledger.calls) == 2


@pytest.mark.parametrize(
    ("segments", "problem"),
    [
        (None, "must be an array"),
        ([{"category": "coding", "weight": 70}], "do not total 100"),
        ([{"category": "coding", "weight": 50}] * 2, "named twice"),
    ],
)
def test_a_wrong_split_is_refused_at_once(rollout, segments, problem):
    result = _split({"session_id": SESSION, "segments": segments})
    assert result.exit_code == 2 and problem in result.output


def test_the_example_in_the_instructions_is_accepted(rollout):
    text = content.codex_turn_instructions(SESSION)
    example = text.split("The split: `hm hm_tokens '", 1)[1].split("'`", 1)[0]
    assert _split(json.loads(example)).exit_code == 0
    assert "self_estimated" not in text + content.codex_block()
