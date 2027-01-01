"""Every turn reaches memory: what fits in a hook's text, and the check that the writer saved."""

# ruff: noqa: F811  (pytest fixtures are imported from setup_env)

from __future__ import annotations

import json
import time

import httpx
import pytest
from typer.testing import CliRunner

from hypermemory_cli import projects
from hypermemory_cli.main import app
from hypermemory_cli.setup import content, hooks, installer
from hypermemory_cli.setup.paths import hook_state_dir

from .setup_env import API, api_mock, env, real_config_untouched  # noqa: F401  (fixtures)

runner = CliRunner()
WRITER = "hypermemory-memory-writer"
DOCUMENTED_LIMIT = 10_000  # Claude Code: a longer hook text becomes a 2,000-character preview


def _invoke(event: str, payload: dict, agent: str = "claude"):
    result = runner.invoke(app, ["hook", event, "--agent", agent], input=json.dumps(payload))
    assert result.exit_code == 0, result.output
    return result


def _context(result) -> str:
    return json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]


def _prompt(text: str = "How do we deploy the API?") -> str:
    """The text a new message gives the agent."""
    return _context(_invoke("user-prompt-submit", {"session_id": "s", "prompt": text}))


def _transcript(path, entries) -> str:
    path.write_text("\n".join(json.dumps(entry) for entry in entries) + "\n")
    return str(path)


def _bash(command: str, result: str = "{}", *, error: bool = False, call: str = "t1") -> list[dict]:
    """A Bash call and its result, as Claude Code records them."""
    use = {"type": "tool_use", "id": call, "name": "Bash", "input": {"command": command}}
    answer = {"type": "tool_result", "tool_use_id": call, "content": result, "is_error": error}
    return [
        {"type": "assistant", "message": {"content": [use]}},
        {"type": "user", "message": {"content": [answer]}},
    ]


def _writer_stops(env, entries, *, active: bool = False, agent_type: str = WRITER):
    path = _transcript(env.tmp / "agent-a1.jsonl", entries)
    payload = {"session_id": "s", "agent_id": "a1", "agent_type": agent_type, "stop_hook_active": active}
    return _invoke("subagent-stop", {**payload, "agent_transcript_path": path})


def _turn_stops(env, uuid: str, *, writer: bool = True, active: bool = False):
    """The main agent's turn `uuid` ends, with or without having started the writer."""
    dispatch = {"type": "tool_use", "id": "d", "name": "Agent", "input": {"subagent_type": WRITER, "prompt": "x"}}
    text = {"type": "text", "text": "Done."}
    parts = [text, dispatch, text] if writer else [text]
    entries = [
        {"type": "user", "uuid": uuid, "message": {"content": "Fix the deploy script please"}},
        {"type": "assistant", "message": {"content": parts}},
    ]
    path = _transcript(env.tmp / "main.jsonl", entries)
    return _invoke("stop", {"session_id": "s", "stop_hook_active": active, "transcript_path": path})


@pytest.fixture
def installed(env, api_mock, monkeypatch):
    """hm setup claude ran; recall finds nothing; the writer check does not wait for a late transcript."""
    api_mock.post(f"{API}/api/v1/memory/recall").respond(json={"count": 0, "results": []})
    installer.install("claude", "user", cwd=env.tmp)
    monkeypatch.setattr(hooks, "TRANSCRIPT_LAG_SECONDS", 0.0)
    return env


SAVED = _bash('hm timeline-write "Fixed the deploy script"')


# ── What Claude Code shows the model ─────────────────────────────────────────


def test_the_largest_recall_never_cuts_the_rules(env, api_mock):
    """The most and the longest results, the user's and the organization's."""
    node = {"node_type": "decision", "description": "x " * 2000}
    results = [{"key": f"decision_{'k' * 150}_{i}", **node} for i in range(50)]
    organization = {"organization_id": "org_acme", "name": "Acme", "count": 50, "results": results}
    projects.bind(projects.project_root(env.tmp), projects.Binding(organization_id="org_acme", name="Acme"))
    api_mock.post(f"{API}/api/v1/memory/recall").mock(
        return_value=httpx.Response(200, json={"results": results, "organization_memory": organization})
    )
    context = _prompt()
    assert len(context) < DOCUMENTED_LIMIT
    assert content.claude_turn_instructions("s") in context
    assert context.index("MANDATORY on this turn") < 2000  # even a preview would show the rules
    assert "- decision_" in context


def test_session_start_fits_with_many_organizations(env, api_mock):
    organizations = [{"organization_id": f"org_{i}", "name": f"Organization {i}", "role": "member"} for i in range(10)]
    api_mock.get(f"{API}/api/v1/memory/overview").respond(json={"total_nodes": 1, "organizations": organizations})
    context = _context(_invoke("session-start", {"session_id": "s"}))
    assert "— mandatory, every turn" in context and "org_9" in context
    assert len(context) < DOCUMENTED_LIMIT


def test_fit_drops_whole_lines_and_says_so():
    text = hooks._fit("rules", "\n".join(f"- result {i}" for i in range(100)), 200, hooks.RESULTS_LEFT_OUT)
    assert len(text) <= 200
    assert text.startswith("rules\n\n- result 0\n") and text.endswith(hooks.RESULTS_LEFT_OUT)
    assert hooks._fit("rules", "- one", 200, hooks.RESULTS_LEFT_OUT) == "rules\n\n- one"


@pytest.mark.parametrize("text", ["<system-reminder>x", "<side-sessions-event>x", "<ci-monitor-event>x"])
def test_messages_of_the_app_are_not_turns(env, api_mock, text):
    route = api_mock.post(f"{API}/api/v1/memory/recall")
    assert "Do not dispatch the memory writer" in _prompt(text)
    assert not route.called


# ── The writer is kept going until it has saved ──────────────────────────────


def test_writer_that_saved_may_finish(installed):
    _turn_stops(installed, "t1")
    assert _writer_stops(installed, SAVED).stdout.strip() == ""
    assert "did not get saved" not in _prompt()


@pytest.mark.parametrize(
    ("entries", "says"),
    [
        ([], "no `hm` command reported an error"),
        (_bash("hm store fact_x 'y'"), "`hm timeline-write` has not succeeded"),
        (_bash('hm timeline-write "x"', "Exit code 4\nnot logged in", error=True), "Exit code 4 not logged in"),
        (_bash('echo "hm is next"'), "no `hm` command reported an error"),
    ],
)
def test_writer_that_did_not_save_is_sent_back(installed, entries, says):
    output = json.loads(_writer_stops(installed, entries).stdout)
    assert output["decision"] == "block"
    assert says in output["reason"]


def test_retry_after_an_error_counts_as_saved(installed):
    failed = _bash('hm timeline-write "x"', "timeout", error=True, call="t0")
    assert _writer_stops(installed, failed + SAVED).stdout.strip() == ""


def test_other_agents_are_left_alone(installed):
    assert _writer_stops(installed, [], agent_type="Explore").stdout.strip() == ""


def test_save_that_keeps_failing_is_handed_to_the_next_turn_once(installed):
    _turn_stops(installed, "t1")
    failed = _bash('hm timeline-write "x"', "Permission denied for hm", error=True)
    outputs = [_writer_stops(installed, failed, active=active) for active in (False, True, True, True)]
    assert [bool(output.stdout.strip()) for output in outputs] == [True, True, True, False]
    context = _prompt()
    assert "An earlier turn of this conversation did not get saved" in context
    assert "Permission denied for hm" in context
    assert "did not get saved" not in _prompt()


def test_turn_without_a_writer_is_handed_to_the_next_turn(installed):
    for active in (False, True, True, True):
        last = _turn_stops(installed, "t1", writer=False, active=active)
    assert last.stdout.strip() == ""
    assert "the memory writer was not started" in _prompt()


def test_writer_that_never_finished_is_reported(installed, monkeypatch):
    _turn_stops(installed, "t1")
    assert "did not get saved" not in _prompt()  # it may still be at work
    later = time.time() + hooks.WRITER_MAX_SECONDS + 60
    monkeypatch.setattr(hooks.time, "time", lambda: later)
    assert "the memory writer never finished" in _prompt()


def test_one_turn_that_ends_twice_counts_once(installed):
    """The writer's completion wakes the conversation, so the same turn ends again."""
    _turn_stops(installed, "t1")
    _writer_stops(installed, SAVED)
    _turn_stops(installed, "t1")
    assert json.loads((hook_state_dir("claude") / "s.json").read_text())["saves"]["running"] == []


def test_writer_that_finishes_before_the_turn_counts_as_finished(installed):
    """A writer run in the foreground finishes before the main agent's Stop."""
    _writer_stops(installed, SAVED)
    _turn_stops(installed, "t1")
    assert json.loads((hook_state_dir("claude") / "s.json").read_text())["saves"]["running"] == []


def test_setup_without_the_writer_check_reports_nothing(env, api_mock):
    """Hooks an older hm installed never see the writer finish, so they must not call it lost."""
    _turn_stops(env, "t1")
    assert not (hook_state_dir("claude") / "s.json").exists()


# ── A conversation that was open before `hm setup` ───────────────────────────


def _agent_call(prompt: str, agent_type: str, *, call: str, error: str | None = None) -> list[dict]:
    """An Agent call and what Claude Code answered: started, or `error`."""
    given = {"subagent_type": agent_type, "prompt": prompt}
    result = {"type": "tool_result", "tool_use_id": call, "content": error or "Async agent launched successfully."}
    if error:
        result["is_error"] = True
    return [
        {
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "id": call, "name": "Agent", "input": given}]},
        },
        {"type": "user", "message": {"content": [result]}},
    ]


def _open_conversation_stops(env, calls: list[dict]):
    """A turn that did `calls`, then wrote its closing line, ends."""
    entries = [
        {"type": "user", "uuid": "t1", "message": {"content": "Fix the deploy script please"}},
        *calls,
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Done."}]}},
    ]
    path = _transcript(env.tmp / "main.jsonl", entries)
    return _invoke("stop", {"session_id": "s", "stop_hook_active": False, "transcript_path": path})


REFUSED = f"Agent type '{WRITER}' not found. Available agents: claude, Explore, general-purpose"


def test_a_writer_that_was_refused_does_not_count(installed):
    refused = _agent_call("x", WRITER, call="d1", error="Something went wrong")
    output = json.loads(_open_conversation_stops(installed, refused).stdout)
    assert output["decision"] == "block"
    assert f"subagent_type '{WRITER}'" in output["reason"]


def test_a_conversation_without_the_agent_is_told_what_works(installed):
    refused = _agent_call("x", WRITER, call="d1", error=REFUSED)
    reason = json.loads(_open_conversation_stops(installed, refused).stdout)["reason"]
    file = hooks._writer_file()
    assert file is not None and f"Read {file} and follow it exactly" in reason
    assert "general-purpose" in reason and "session_id: s" in reason


def test_the_stand_in_counts_and_is_never_called_lost(installed, monkeypatch):
    refused = _agent_call("x", WRITER, call="d1", error=REFUSED)
    stand_in = _agent_call(f"Read {hooks._writer_file()} and follow it exactly", "general-purpose", call="d2")
    assert _open_conversation_stops(installed, refused + stand_in).stdout.strip() == ""
    later = time.time() + hooks.WRITER_MAX_SECONDS + 60
    monkeypatch.setattr(hooks.time, "time", lambda: later)
    assert "did not get saved" not in _prompt()


def test_a_message_from_another_session_is_a_turn(installed):
    """Claude Code marks it as meta, yet it asks for work, so it needs the writer too."""
    entries = [
        {"type": "user", "uuid": "t1", "message": {"content": "Fix the deploy script please"}},
        *_agent_call("x", WRITER, call="d1"),
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Done."}]}},
        {
            "type": "user",
            "uuid": "t2",
            "isMeta": True,
            "origin": {"kind": "peer"},
            "message": {"content": "Another Claude session sent a message:\nNow run the tests"},
        },
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "They pass."}]}},
    ]
    path = _transcript(installed.tmp / "main.jsonl", entries)
    output = json.loads(_invoke("stop", {"session_id": "s", "transcript_path": path}).stdout)
    assert output["decision"] == "block" and "no hypermemory-memory-writer dispatch" in output["reason"]


def _woken(env, *dispatches: str) -> list:
    """One turn that the app woke for a finished job, with a writer started per id; its running saves."""
    text = {"type": "text", "text": "Done."}
    entries = [{"type": "user", "uuid": "u1", "message": {"content": "Upload the app please"}}]
    for call in dispatches:
        given = {"subagent_type": WRITER, "prompt": "x"}
        dispatch = {"type": "tool_use", "id": call, "name": "Agent", "input": given}
        entries.append({"type": "assistant", "message": {"content": [text, dispatch, text]}})
        entries.append({"type": "user", "message": {"content": "<task-notification>done</task-notification>"}})
    _invoke("stop", {"session_id": "s", "transcript_path": _transcript(env.tmp / "main.jsonl", entries)})
    return json.loads((hook_state_dir("claude") / "s.json").read_text())["saves"]["running"]


def test_a_second_writer_for_a_finished_job_is_a_save_of_its_own(installed):
    _prompt()
    assert len(_woken(installed, "d1")) == 1
    assert len(_woken(installed, "d1")) == 1  # woken again, nothing new started
    assert len(_woken(installed, "d1", "d2")) == 2


def test_a_turn_counted_before_the_update_is_not_counted_again(installed):
    _prompt()
    path = hook_state_dir("claude") / "s.json"
    state = json.loads(path.read_text())
    path.write_text(json.dumps({**state, "saves": {"running": [], "early": 0, "unsaved": [], "turn": "u1"}}))
    assert _woken(installed, "d1") == []
