"""The Claude Code Stop hook reports exact token usage, and `hm timeline-write --usage` passes it on."""

# ruff: noqa: F811  (pytest fixtures are imported from setup_env)

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from hypermemory_cli.main import app
from hypermemory_cli.setup import content, hooks, usage

from .conftest import load_contract
from .setup_env import API, api_mock, env, real_config_untouched  # noqa: F401  (fixtures)

runner = CliRunner()
TOKENS_URL = f"{API}/api/v1/memory/hm_tokens"
TIMELINE_URL = f"{API}/api/v1/memory/timeline/write"
SESSION = "sess-tokens"
CODING = [{"category": "coding", "weight": 70}, {"category": "memory", "weight": 30}]


class Conversation:
    """A Claude Code transcript under construction, with times after the recorded prompt."""

    def __init__(self, tmp: Path) -> None:
        self.path = tmp / "project" / f"{SESSION}.jsonl"
        self.path.parent.mkdir()
        self.clock = datetime.now(timezone.utc) + timedelta(seconds=1)
        self.calls = 0

    def _write(self, path: Path, entry: dict) -> None:
        self.clock += timedelta(milliseconds=10)
        stamp = self.clock.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as handle:
            handle.write(json.dumps({"timestamp": stamp, **entry}) + "\n")

    def user(self, text: str) -> None:
        self._write(self.path, {"type": "user", "message": {"role": "user", "content": text}})

    def handback(self, call: str) -> None:
        """The report an agent hands back when it ends, as Claude Code writes it."""
        text = 'Another Claude session sent a message:\n<agent-message from="a1">\n[Subagent hand-back] Saved.'
        origin = {"kind": "peer", "handback": True, "handbackToolUseId": call}
        self._write(self.path, {"type": "user", "isMeta": True, "origin": origin, "message": {"content": text}})

    def call(
        self, *parts: dict, model: str = "claude-opus-5-5", tokens=(1, 2, 3, 4), thinking=None, path: Path | None = None
    ) -> None:
        """One model call, written as one line per content block, each with the whole usage.

        `thinking` is how much of the output was thinking; None writes the usage of an older
        Claude Code, which does not say.
        """
        self.calls += 1
        names = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
        details = {} if thinking is None else {"output_tokens_details": {"thinking_tokens": thinking}}
        for part in parts or ({"type": "text", "text": "Done."},):
            message = {
                "id": f"msg_{self.calls}",
                "model": model,
                "content": [part],
                "usage": {**dict(zip(names, tokens, strict=True)), **details},
            }
            self._write(path or self.path, {"type": "assistant", "message": message})

    def subagent(self, **kwargs) -> None:
        self.call(path=self.path.with_suffix("") / "subagents" / "agent-1.jsonl", **kwargs)

    def turn(self, segments: str | None = "segments: coding 70, memory 30", **kwargs) -> None:
        """A whole turn: the prompt, the writer dispatch and the closing line."""
        self.user("Fix the deploy script please")
        block = f"SUMMARY:\nDone: it\n\nTOKENS:\nsession_id: {SESSION}\n" + (segments or "")
        self.call(
            {"type": "text", "text": "Fixed."},
            {
                "type": "tool_use",
                "id": "call_writer",
                "name": "Agent",
                "input": {"subagent_type": "hypermemory-memory-writer", "prompt": block},
            },
            **kwargs,
        )
        self.call(**kwargs)


def _hook(event: str, **payload) -> object:
    stdin = json.dumps({"session_id": SESSION, **payload})
    result = runner.invoke(app, ["hook", event, "--agent", "claude"], input=stdin)
    assert result.exit_code == 0, result.output
    return result


def _stop(conversation: Conversation):
    return _hook("stop", transcript_path=str(conversation.path))


def _sent(route) -> list[dict]:
    return [json.loads(call.request.content) for call in route.calls]


def _state() -> dict:
    return hooks._read_state(hooks._state_path("claude", SESSION))


@pytest.fixture
def conversation(env, api_mock):
    """A conversation whose first prompt the prompt hook has recorded."""
    _hook("user-prompt-submit", prompt="thanks")
    return Conversation(env.tmp)


@pytest.fixture
def ledger(api_mock):
    return api_mock.post(TOKENS_URL).respond(json={"event_id": "evt-1", "duplicate": False})


def test_stop_reports_each_model_once_with_exact_counts(conversation, ledger):
    conversation.turn(tokens=(10, 20, 300, 4000))
    conversation.call(model=usage.SYNTHETIC_MODEL, tokens=(9, 9, 9, 9))
    conversation.subagent(model="claude-haiku-5-5", tokens=(1, 2, 3, 4))
    conversation.call(tokens=(10, 20, 300, 4000), thinking=15)
    result = _stop(conversation)
    assert result.stdout.strip() == "" and result.stderr.strip() == ""

    haiku, opus = _sent(ledger)
    assert (haiku["model"], opus["model"]) == ("claude-haiku-5-5", "claude-opus-5-5")
    # Text written to the cache is new input; only what was read again is cache.
    names = ("input_tokens", "output_tokens", "cache_tokens", "reasoning_tokens")
    assert [opus[key] for key in names] == [930, 60, 12000, 15]
    assert [haiku[key] for key in names] == [4, 2, 4, 0]
    assert opus["turn_sequence"] == haiku["turn_sequence"] + 1
    for report in (haiku, opus):
        assert report["measurement_quality"] == "client_exact" and report["segments"] == CODING
        assert report["session_id"] == SESSION and report["ai_tool"] == "claude_code"


def test_reports_match_the_server_contract(conversation, ledger):
    """Every field is one hm_tokens takes, and every required one is there."""
    contract = load_contract("HM_MEMORY_CONTRACT")
    tool = next(tool for tool in contract["mcp"]["tools"] if tool["name"] == "hm_tokens")["input_schema"]
    conversation.turn()
    _stop(conversation)
    [report] = _sent(ledger)
    assert set(report) <= set(tool["properties"]) and set(tool["required"]) <= set(report)


def test_the_next_turn_counts_only_what_is_new(conversation, ledger):
    conversation.turn(tokens=(1, 1, 0, 0))
    _stop(conversation)
    _stop(conversation)  # nothing new: nothing sent
    assert len(ledger.calls) == 1
    # The writer still runs when the turn ends; its tokens belong to the next turn.
    conversation.subagent(model="claude-sonnet-5-5", tokens=(5, 5, 0, 0))
    conversation.turn(tokens=(2, 2, 0, 0))
    _stop(conversation)
    _, opus, sonnet = _sent(ledger)
    assert (opus["input_tokens"], sonnet["input_tokens"]) == (4, 5)


def test_a_blocked_turn_is_counted_when_it_ends(conversation, ledger):
    conversation.user("Fix the deploy script please")
    conversation.call(tokens=(1, 1, 0, 0))
    assert json.loads(_stop(conversation).stdout)["decision"] == "block"
    assert not ledger.calls
    conversation.turn(tokens=(1, 1, 0, 0))
    _stop(conversation)
    [report] = _sent(ledger)
    assert report["input_tokens"] == 3


def test_a_conversation_running_before_the_upgrade_does_not_report_its_past(env, api_mock, ledger):
    conversation = Conversation(env.tmp)
    conversation.clock -= timedelta(hours=1)
    conversation.turn(tokens=(1000, 1000, 0, 0))
    _stop(conversation)  # no prompt recorded yet
    assert not ledger.calls
    _hook("user-prompt-submit", prompt="thanks")
    conversation.clock += timedelta(hours=1)
    conversation.turn(tokens=(1, 1, 0, 0))
    _stop(conversation)
    [report] = _sent(ledger)
    assert report["input_tokens"] == 2


def test_an_unreachable_server_delays_reports_and_loses_none(conversation, api_mock):
    route = api_mock.post(TOKENS_URL).mock(side_effect=httpx.ConnectError("down"))
    conversation.turn(tokens=(1, 1, 0, 0))
    assert "1 token reports wait for the next turn" in _stop(conversation).stderr
    [first] = _sent(route)

    route.mock(side_effect=None, return_value=httpx.Response(200, json={"event_id": "e", "duplicate": False}))
    conversation.turn(tokens=(7, 7, 0, 0))
    _stop(conversation)
    _, again, second = _sent(route)
    # Sent again unchanged, so a report whose answer was lost is recorded once.
    assert again == first and second["input_tokens"] == 14
    assert _state()["token_reports"] == []


def test_a_refused_report_does_not_hold_up_later_ones(conversation, api_mock):
    route = api_mock.post(TOKENS_URL).mock(
        side_effect=[
            httpx.Response(400, json={"error": "validation_failed", "detail": "bad model", "retryable": False}),
            httpx.Response(200, json={"event_id": "e", "duplicate": False}),
        ]
    )
    conversation.turn()
    assert "refused and dropped" in _stop(conversation).stderr
    conversation.turn()
    assert _stop(conversation).stderr.strip() == ""
    assert len(route.calls) == 2 and _state()["token_reports"] == []


def test_signed_out_keeps_the_reports(conversation, ledger, monkeypatch):
    conversation.turn()
    monkeypatch.delenv("HYPERMEMORY_API_KEY")
    assert "waiting" in _stop(conversation).stderr
    assert not ledger.calls and len(_state()["token_reports"]) == 1


@pytest.mark.parametrize(
    ("line", "problem"),
    [
        (None, "no segments line"),
        ("segments: mostly coding", "not a list like"),
        ("segments: coding 70", "do not total 100"),
        ("segments: coding 50, coding 50", "named twice"),
        ("segments: context 100", "'context' is not one of"),
    ],
)
def test_work_the_dispatch_does_not_classify_is_unmatched(conversation, ledger, line, problem):
    conversation.turn(segments=line)
    assert problem in _stop(conversation).stderr
    [report] = _sent(ledger)
    assert report["segments"] == usage.UNCLASSIFIED


def _finished(call: str) -> str:
    """The app's message that a background task is done."""
    return f"<task-notification>\n<task-id>a1</task-id>\n<tool-use-id>{call}</tool-use-id>\n</task-notification>"


@pytest.mark.parametrize(
    ("messages", "segments"),
    [
        ([_finished("call_writer")], usage.MEMORY_WORK),
        ([_finished("call_other")], usage.UNCLASSIFIED),
        ([_finished("call_writer"), _finished("call_other")], usage.UNCLASSIFIED),
        ([_finished("call_writer"), "thanks"], usage.UNCLASSIFIED),
    ],
)
def test_waking_up_for_the_finished_writer_is_memory_work(conversation, ledger, messages, segments):
    """The writer works after the turn ended; its calls are counted when its end wakes the conversation."""
    conversation.turn()
    _stop(conversation)
    conversation.subagent(model="claude-sonnet-5-5")
    for message in messages:
        conversation.user(message)
    conversation.call()
    _stop(conversation)
    assert [report["segments"] for report in _sent(ledger)[1:]] == [segments, segments]


@pytest.mark.parametrize(("call", "segments"), [("call_writer", usage.MEMORY_WORK), ("call_other", usage.UNCLASSIFIED)])
def test_waking_up_for_the_writer_report_is_memory_work(conversation, ledger, call, segments):
    """The writer's report wakes the conversation like its notification does."""
    conversation.turn()
    _stop(conversation)
    conversation.subagent(model="claude-sonnet-5-5")
    conversation.handback(call)
    conversation.call()
    _stop(conversation)
    assert [report["segments"] for report in _sent(ledger)[1:]] == [segments, segments]


def test_the_instructions_show_the_line_the_hook_reads():
    """The example in the prompt hook's text must parse, and no Claude text asks for an estimate."""
    block = content.claude_tokens_block("s1")
    example = block.split("written exactly like `", 1)[1].split("`", 1)[0]
    segments, problem = usage.parse_segments(f"segments: {example}")
    assert problem is None and sum(segment["weight"] for segment in segments) == 100
    assert "session_id: s1" in block
    for text in (content.writer_agent(), content.claude_block(), content.claude_turn_instructions("s1")):
        assert "self_estimated" not in text
        assert "never run `hm hm_tokens`" in text or "do not run `hm hm_tokens`" in text


def test_an_estimate_for_a_counted_session_is_not_sent(conversation, ledger):
    """What a writer installed by an older `hm setup` would still send."""
    report = {
        "ai_tool": "claude_code",
        "provider": "anthropic",
        "model": "claude-opus-5-5",
        "session_id": SESSION,
        "turn_sequence": 1,
        "measurement_quality": "self_estimated",
        "segments": CODING,
    }
    result = runner.invoke(app, ["hm_tokens", json.dumps(report)])
    assert result.exit_code == 0 and json.loads(result.stdout)["recorded"] is False
    assert not ledger.calls
    # Sessions without the hooks and exact reports still go through.
    for change in ({"session_id": "another"}, {"measurement_quality": "client_exact"}):
        assert runner.invoke(app, ["hm_tokens", json.dumps({**report, **change})]).exit_code == 0
    assert len(ledger.calls) == 2


def test_timeline_write_passes_usage_and_segments(env, api_mock):
    route = api_mock.post(TIMELINE_URL).respond(json={"summary": "x", "usage_recorded": {"through": "t"}})
    counts = {"ai_tool": "my-agent", "models": [{"model": "m", "input_tokens": 1}]}
    result = runner.invoke(
        app, ["timeline-write", "x", "--usage", json.dumps(counts), "--segments", json.dumps(CODING)]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(route.calls[0].request.content) == {"summary": "x", "usage": counts, "segments": CODING}


@pytest.mark.parametrize(
    ("options", "problem"),
    [
        (["--segments", json.dumps(CODING)], "needs --usage"),
        (["--usage", "{}", "--segments", '[{"category":"context","weight":100}]'], "not one of"),
        (["--usage", "[]"], "must be a JSON object"),
    ],
)
def test_timeline_write_refuses_malformed_usage_locally(env, api_mock, options, problem):
    route = api_mock.post(TIMELINE_URL)
    result = runner.invoke(app, ["timeline-write", "x", *options])
    assert result.exit_code == 2 and problem in " ".join(result.output.replace("│", " ").split())
    assert not route.calls
