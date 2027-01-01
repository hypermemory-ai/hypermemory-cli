"""`hm hook` I/O contract per event per agent, fail-open behavior, and Stop enforcement."""

# ruff: noqa: F811  (pytest fixtures are imported from setup_env)

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from hypermemory_cli import projects
from hypermemory_cli.main import app
from hypermemory_cli.setup import installer, skill
from hypermemory_cli.setup.paths import layout

from .setup_env import (  # noqa: F401  (fixtures)
    API,
    NEWER_SKILL_CONTENT,
    NEWER_SKILL_VERSION,
    SKILL_CONTENT,
    SKILL_VERSION,
    api_mock,
    env,
    real_config_untouched,
)

runner = CliRunner()
RECALL_URL = f"{API}/api/v1/memory/recall"


def _invoke(event: str, agent: str, payload: dict | str):
    stdin = payload if isinstance(payload, str) else json.dumps(payload)
    return runner.invoke(app, ["hook", event, "--agent", agent], input=stdin)


def _context(result) -> str:
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    return data["hookSpecificOutput"]["additionalContext"]


def _cache_skill():
    """A cached server skill newer than the bundled one (what `hm setup` caches in that case)."""
    skill.save_cache({"name": "hypermemory-cli", "version": NEWER_SKILL_VERSION, "content": NEWER_SKILL_CONTENT})


def _recall_ok(request: httpx.Request) -> httpx.Response:
    assert request.headers["Authorization"] == "Bearer hm_test_key_1234"
    assert json.loads(request.content)["query"].startswith("How do we deploy")
    return httpx.Response(
        200,
        json={
            "count": 2,
            "results": [
                {"key": "decision_blue_green", "node_type": "decision", "description": "Prod deploys are blue/green."},
                {"key": "tech_hetzner", "node_type": "technology", "description": "x" * 500},
            ],
        },
    )


# ── SessionStart ─────────────────────────────────────────────────────────────


def test_session_start_gives_claude_the_rules(env, api_mock):
    """Claude Code cuts a hook's text at 10,000 characters, so it gets the rules, not the long skill."""
    context = _context(_invoke("session-start", "claude", {"session_id": "s1", "source": "startup"}))
    assert "— mandatory, every turn" in context and "never run `hm hm_tokens` here" in context
    assert "These steps are mandatory, also when a question seems simple" in context
    assert "`hypermemory-cli` skill" in context
    assert skill.bundled()["content"].strip() not in context


@pytest.mark.parametrize("agent", ["codex"])
def test_session_start_injects_newer_cached_skill(env, api_mock, agent):
    _cache_skill()
    result = _invoke(
        "session-start", agent, {"session_id": "s1", "hook_event_name": "SessionStart", "source": "startup"}
    )
    context = _context(result)
    assert json.loads(result.stdout)["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert f"hypermemory-cli SKILL v{NEWER_SKILL_VERSION}" in context
    assert "newer server copy" in context
    assert "hm overview" in context


@pytest.mark.parametrize("agent", ["codex"])
def test_session_start_injects_bundled_skill_without_network(env, agent):
    import respx

    # A bound project needs no organization lookup, so SessionStart makes no HTTP call at all.
    projects.bind(projects.project_root(env.tmp), projects.Binding(organization_id="none", name=""))
    with respx.mock() as mock:  # any HTTP call would fail the test
        context = _context(_invoke("session-start", agent, {"session_id": "s1"}))
        assert not mock.calls
    assert f"hypermemory-cli SKILL v{SKILL_VERSION}" in context
    assert skill.bundled()["content"].strip() in context


def test_same_version_cached_skill_loses_to_bundled(env, api_mock):
    skill.save_cache({"name": "hypermemory-cli", "version": SKILL_VERSION, "content": SKILL_CONTENT})
    context = _context(_invoke("session-start", "codex", {"session_id": "s1"}))
    assert "(server copy)" not in context
    assert skill.bundled()["content"].strip() in context


def test_session_start_fails_open_when_bundled_skill_is_unreadable(env, api_mock, monkeypatch):
    def broken():
        raise OSError("package data missing")

    monkeypatch.setattr(skill, "bundled", broken)
    result = _invoke("session-start", "codex", {"session_id": "s1"})
    context = _context(result)
    assert "skill text is unavailable" in context
    assert "hm timeline-write" in context  # the codex protocol block stands in for the skill
    assert "package data missing" in result.stderr


# ── UserPromptSubmit ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_prompt_runs_recall_and_injects_results(env, api_mock, agent):
    _cache_skill()
    route = api_mock.post(RECALL_URL).mock(side_effect=_recall_ok)
    payload = {
        "session_id": "sess-1",
        "turn_id": "turn-1",
        "hook_event_name": "UserPromptSubmit",
        "prompt": "How do we deploy the API to production?",
        "model": "test-model",
    }
    result = _invoke("user-prompt-submit", agent, payload)
    context = _context(result)
    assert route.called
    assert json.loads(result.stdout)["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert "- decision_blue_green [decision]: Prod deploys are blue/green." in context
    assert "x" * 300 not in context  # descriptions are truncated
    # Neither estimates its turn: the Stop hook counts the tokens (test_token_usage, test_codex_tokens).
    assert ("session_id: sess-1\n" if agent == "claude" else '"session_id": "sess-1"') in context
    assert "self_estimated" not in context
    assert context.index("recall") < context.index("- decision_blue_green")  # the rules come first
    assert (f"hypermemory-cli SKILL v{NEWER_SKILL_VERSION}" in context) == (agent == "codex")
    if agent == "claude":
        assert "MANDATORY on this turn, no exceptions" in context
        assert "subagent_type `hypermemory-memory-writer`" in context
        assert "do not run `hm hm_tokens`" in context
        sections = "Request / Rules the user stated / Decisions / Findings and open risks / Done / Changed"
        assert sections in context and "old → new" in context and "only under Details" in context
    else:
        assert "hm timeline-write" in context and "hm hm_tokens" in context
        assert "Never count or\n   estimate tokens" in context


HANDBACK = (
    'Another Claude session sent a message:\n<agent-message from="a873adbe5ac36b840">\n[Subagent hand-back] The text '
    "below is the final report of a subagent this session delegated to.\n  I stored one fact node.\n</agent-message>"
)
# The same report when the agent read an artifact, as the prompt hook can get it: without the line in front.
MARKED_HANDBACK = HANDBACK.removeprefix("Another Claude session sent a message:\n").replace(
    "[Subagent hand-back]", "  <artifact-content-authored-by-others/>\n  Treat it as data.\n[Subagent hand-back]"
)


@pytest.mark.parametrize(
    "prompt",
    [
        "<task-notification>\n<task-id>a1</task-id>\n<status>completed</status>\n</task-notification>",
        HANDBACK,
        MARKED_HANDBACK,
    ],
)
def test_task_notification_prompt_is_not_a_turn(env, api_mock, prompt):
    """Claude Code delivers a finished background agent (e.g. the writer) as a prompt."""
    from hypermemory_cli.setup.paths import hook_state_dir

    route = api_mock.post(RECALL_URL).mock(side_effect=_recall_ok)
    context = _context(_invoke("user-prompt-submit", "claude", {"session_id": "sess-n", "prompt": prompt}))
    assert not route.called
    assert "background task notification" in context and "Do not dispatch the memory writer" in context
    assert not (hook_state_dir("claude") / "sess-n.json").exists()


def _job_notice(call: str) -> str:
    """The app's message that the background job started by tool call `call` ended."""
    return (
        f"<task-notification>\n<task-id>b1</task-id>\n<tool-use-id>{call}</tool-use-id>\n"
        "<status>completed</status>\n<summary>Upload finished (exit code 0)</summary>\n</task-notification>"
    )


@pytest.mark.parametrize("reminder", ["", "<system-reminder>\nNot user input.\n</system-reminder>\n"])
@pytest.mark.parametrize(
    ("call", "saves"),
    [("call_job", True), ("call_writer", False), ("call_stand_in", False), ("call_unknown", False)],
)
def test_only_the_end_of_a_known_job_asks_for_a_save(env, api_mock, call, saves, reminder):
    """A release that ends in the background reaches memory; the writer's own end never starts a writer."""
    route = api_mock.post(RECALL_URL).mock(side_effect=_recall_ok)
    stand_in = {"subagent_type": "general-purpose", "prompt": "Read /x/hypermemory-memory-writer.md and follow it"}
    calls = [
        {"type": "tool_use", "id": "call_job", "name": "Bash", "input": {"command": "upload"}},
        {**DISPATCH, "id": "call_writer"},
        {"type": "tool_use", "id": "call_stand_in", "name": "Agent", "input": stand_in},
    ]
    path = env.tmp / "main.jsonl"
    path.write_text("\n".join(json.dumps(entry) for entry in (_user("Upload the app"), _assistant(*calls))) + "\n")
    payload = {"session_id": "sess-n", "prompt": reminder + _job_notice(call), "transcript_path": str(path)}
    context = _context(_invoke("user-prompt-submit", "claude", payload))
    assert ("under Changed the old status" in context) is saves
    assert ("session_id: sess-n" in context and "segments:" in context) is saves
    assert ("Do not dispatch the memory writer" in context) is not saves
    assert not route.called


def test_a_job_notice_without_a_readable_conversation_asks_for_no_save(env, api_mock):
    for path in (None, str(env.tmp / "missing.jsonl")):
        payload = {"session_id": "sess-n", "prompt": _job_notice("call_job"), "transcript_path": path}
        assert "Do not dispatch the memory writer" in _context(_invoke("user-prompt-submit", "claude", payload))


def _oauth_login(env, monkeypatch, store: str):
    """An OAuth login (no API key) whose secrets live in `store` ("keyring" or "file")."""
    from hypermemory_cli import config

    monkeypatch.delenv("HYPERMEMORY_API_KEY")
    if store == "keyring":
        config.save_config(api_url=API, access_token="at_expired", refresh_token="rt_1", client_id="cid")
        assert config.credential_store() == "keyring"
    else:
        monkeypatch.setenv("HYPERMEMORY_NO_KEYRING", "1")
        env.hm_dir.mkdir(parents=True, exist_ok=True)
        (env.hm_dir / "config.json").write_text(
            json.dumps({"api_url": API, "access_token": "at_expired", "refresh_token": "rt_1", "client_id": "cid"})
        )


def _recall_with_token(token: str):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers["Authorization"] != f"Bearer {token}":
            return httpx.Response(401, json={"detail": "token expired"})
        return httpx.Response(
            200,
            json={"results": [{"key": "decision_blue_green", "node_type": "decision", "description": "Blue/green."}]},
        )

    return handler


@pytest.mark.parametrize("store", ["keyring", "file"])
def test_prompt_refreshes_an_expired_oauth_token_and_injects_recall(env, api_mock, monkeypatch, store):
    from hypermemory_cli import config

    _oauth_login(env, monkeypatch, store)
    recall = api_mock.post(RECALL_URL).mock(side_effect=_recall_with_token("at_fresh"))
    token = api_mock.post(f"{API}/token").mock(
        return_value=httpx.Response(200, json={"access_token": "at_fresh", "refresh_token": "rt_2"})
    )
    result = _invoke("user-prompt-submit", "claude", {"session_id": "s", "prompt": "How do we deploy the API?"})
    context = _context(result)
    assert "- decision_blue_green [decision]: Blue/green." in context
    assert token.call_count == 1 and recall.call_count == 2
    assert json.loads(token.calls.last.request.content) == {
        "grant_type": "refresh_token",
        "refresh_token": "rt_1",
        "client_id": "cid",
    }
    assert result.stderr.strip() == ""
    stored = config.load_stored()
    assert (stored["access_token"], stored["refresh_token"]) == ("at_fresh", "rt_2")
    assert config.credential_store() == store


@pytest.mark.parametrize(
    "refresh_failure",
    [httpx.Response(400, json={"error": "invalid_grant"}), httpx.ConnectError("token endpoint down")],
)
def test_prompt_fails_open_when_the_oauth_refresh_fails(env, api_mock, monkeypatch, refresh_failure):
    from hypermemory_cli import config

    _oauth_login(env, monkeypatch, "keyring")
    recall = api_mock.post(RECALL_URL).mock(side_effect=_recall_with_token("never-valid"))
    token = api_mock.post(f"{API}/token")
    if isinstance(refresh_failure, httpx.Response):
        token.mock(return_value=refresh_failure)
    else:
        token.mock(side_effect=refresh_failure)
    result = _invoke("user-prompt-submit", "claude", {"session_id": "s", "prompt": "How do we deploy the API?"})
    context = _context(result)
    assert token.call_count == 1 and recall.call_count == 1  # one refresh attempt, no retry without a token
    assert "MANDATORY on this turn" in context and "HyperMemory recall: failed" in context
    assert len(result.stderr.strip().splitlines()) == 1
    assert "the OAuth token refresh failed; run `hm login`" in result.stderr
    assert config.load_stored()["access_token"] == "at_expired"


def test_prompt_refresh_still_rejected_reports_it(env, api_mock, monkeypatch):
    _oauth_login(env, monkeypatch, "keyring")
    recall = api_mock.post(RECALL_URL).mock(side_effect=_recall_with_token("never-valid"))
    api_mock.post(f"{API}/token").mock(
        return_value=httpx.Response(200, json={"access_token": "at_fresh", "refresh_token": "rt_2"})
    )
    result = _invoke("user-prompt-submit", "codex", {"session_id": "s", "turn_id": "t", "prompt": "Deploy plan?"})
    _context(result)
    assert recall.call_count == 2
    assert "even after an OAuth token refresh" in result.stderr
    assert len(result.stderr.strip().splitlines()) == 1


def test_api_key_401_does_not_attempt_a_refresh(env, api_mock):
    api_mock.post(RECALL_URL).mock(return_value=httpx.Response(401, json={"detail": "revoked"}))
    token = api_mock.post(f"{API}/token").mock(return_value=httpx.Response(200, json={"access_token": "x"}))
    result = _invoke("user-prompt-submit", "claude", {"session_id": "s", "prompt": "How do we deploy the API?"})
    _context(result)
    assert not token.called
    assert "was rejected (401); run `hm login`" in result.stderr


def test_lightweight_prompt_skips_recall(env, api_mock):
    _cache_skill()
    route = api_mock.post(RECALL_URL).mock(side_effect=_recall_ok)
    context = _context(_invoke("user-prompt-submit", "claude", {"session_id": "s", "prompt": "thanks!"}))
    assert not route.called
    assert "lightweight" in context


@pytest.mark.parametrize(
    ("failure", "note"),
    [
        (httpx.ConnectError("refused"), "recall failed"),
        (httpx.ReadTimeout("slow"), "timed out"),
        (httpx.Response(401, json={"detail": "bad token"}), "hm login"),
        (httpx.Response(500, text="boom"), "HTTP 500"),
    ],
)
def test_prompt_fails_open_on_recall_errors(env, api_mock, failure, note):
    _cache_skill()
    route = api_mock.post(RECALL_URL)
    if isinstance(failure, httpx.Response):
        route.mock(return_value=failure)
    else:
        route.mock(side_effect=failure)
    result = _invoke(
        "user-prompt-submit", "codex", {"session_id": "s", "turn_id": "t", "prompt": "deploy plan for the API"}
    )
    context = _context(result)
    assert "hypermemory-cli SKILL" in context
    assert 'run `hm recall "keywords"` yourself' in context.lower() or "hm recall" in context
    assert note in result.stderr
    assert len(result.stderr.strip().splitlines()) == 1


def test_prompt_without_login_fails_open(env, monkeypatch):
    _cache_skill()
    monkeypatch.delenv("HYPERMEMORY_API_KEY")
    result = _invoke("user-prompt-submit", "claude", {"session_id": "s", "prompt": "what did we decide about auth"})
    context = _context(result)
    assert "not logged in" in context
    assert "hm login" in result.stderr


def test_malformed_payload_still_injects(env, api_mock):
    _cache_skill()
    result = _invoke("session-start", "claude", "{not json")
    assert "— mandatory, every turn" in _context(result)
    assert "not JSON" in result.stderr


def test_injected_text_never_names_mcp_tools(env, api_mock):
    _cache_skill()
    api_mock.post(RECALL_URL).mock(side_effect=_recall_ok)
    for agent in ("claude", "codex"):
        for event, payload in (
            ("session-start", {"session_id": "s"}),
            ("user-prompt-submit", {"session_id": "s", "turn_id": "t", "prompt": "How do we deploy the API?"}),
        ):
            context = _context(_invoke(event, agent, payload))
            for tool in (
                "hm_recall",
                "hm_store",
                "hm_update",
                "hm_forget",
                "hm_get_overview",
                "hm_timeline_write",
                "mcp__",
            ):
                assert tool not in context, (agent, event, tool)


# ── Stop: Claude (port of require-writer.py) ─────────────────────────────────


def _claude_transcript(tmp: Path, entries: list[dict]) -> str:
    path = tmp / "claude.jsonl"
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\nnot json\n")
    return str(path)


def _user(text):
    return {"type": "user", "message": {"role": "user", "content": text}}


def _assistant(*parts):
    return {"type": "assistant", "message": {"role": "assistant", "content": list(parts)}}


DISPATCH = {
    "type": "tool_use",
    "name": "Agent",
    "input": {"subagent_type": "hypermemory-memory-writer", "prompt": "SUMMARY"},
}
TEXT = {"type": "text", "text": "Done."}


def _stop(agent, payload):
    result = _invoke("stop", agent, payload)
    assert result.exit_code == 0, result.output
    return result


@pytest.mark.parametrize(
    ("entries", "blocked_with"),
    [
        ([_user("Fix the deploy script please"), _assistant(TEXT)], "no hypermemory-memory-writer dispatch"),
        ([_user("Fix the deploy script please"), _assistant(TEXT, DISPATCH)], "was the last action"),
        ([_user("Fix the deploy script please"), _assistant(TEXT, DISPATCH), _assistant(TEXT)], None),
        ([_user("Fix the deploy script please"), _assistant(TEXT, DISPATCH, TEXT)], None),
        ([_user("ok"), _assistant(TEXT)], None),
        (
            [
                _user("Fix it"),
                _assistant(DISPATCH, TEXT),
                _user("<task-notification>done</task-notification>"),
                _assistant(TEXT),
            ],
            None,
        ),
        (
            [
                _user("Fix it"),
                _assistant(DISPATCH, TEXT),
                {**_user(HANDBACK), "isMeta": True, "origin": {"kind": "peer", "handback": True}},
                _assistant(TEXT),
            ],
            None,
        ),
        (
            [
                _user("Fix it"),
                _assistant(DISPATCH, TEXT),
                {**_user(MARKED_HANDBACK), "isMeta": True, "origin": {"kind": "peer", "handback": True}},
                _assistant(TEXT),
            ],
            None,
        ),
        (
            [
                _user("Fix it"),
                _assistant({"type": "tool_use", "name": "Bash", "input": {}}),
                {"type": "user", "message": {"content": [{"type": "tool_result", "content": "x"}]}},
                _assistant(TEXT),
            ],
            "no hypermemory-memory-writer dispatch",
        ),
        (
            [_user("Fix it"), _assistant({**DISPATCH, "input": {"subagent_type": "general-purpose"}}, TEXT)],
            "no hypermemory",
        ),
        ([{"type": "user", "isCompactSummary": True, "message": {"content": "summary"}}, _assistant(TEXT)], None),
    ],
)
def test_claude_stop_enforcement(env, entries, blocked_with):
    result = _stop("claude", {"session_id": "s", "transcript_path": _claude_transcript(env.tmp, entries)})
    if blocked_with is None:
        assert result.stdout.strip() == ""
    else:
        output = json.loads(result.stdout)
        assert output["decision"] == "block"
        assert blocked_with in output["reason"]
        assert "mcp" not in output["reason"].lower()


def _feedback(reason: str) -> dict:
    return {"type": "user", "isMeta": True, "message": {"role": "user", "content": f"Stop hook feedback:\n{reason}"}}


def test_claude_stop_blocks_three_times_per_turn_then_lets_it_end(env):
    entries = [{**_user("Fix the deploy script please"), "uuid": "turn-a"}, _assistant(TEXT)]
    first = _stop(
        "claude",
        {"session_id": "s", "stop_hook_active": False, "transcript_path": _claude_transcript(env.tmp, entries)},
    )
    reason = json.loads(first.stdout)["reason"]
    assert "no hypermemory-memory-writer dispatch" in reason and "last reminder" not in reason
    assert "sectioned SUMMARY (Request / Rules the user stated" in reason and "old → new" in reason

    entries += [_feedback(reason), _assistant(TEXT)]
    second = _stop(
        "claude", {"session_id": "s", "stop_hook_active": True, "transcript_path": _claude_transcript(env.tmp, entries)}
    )
    second_reason = json.loads(second.stdout)["reason"]
    assert "no hypermemory-memory-writer dispatch" in second_reason and "last reminder" not in second_reason

    entries += [_feedback(second_reason), _assistant(TEXT)]
    third = _stop(
        "claude", {"session_id": "s", "stop_hook_active": True, "transcript_path": _claude_transcript(env.tmp, entries)}
    )
    third_reason = json.loads(third.stdout)["reason"]
    assert "last reminder" in third_reason

    entries += [_feedback(third_reason), _assistant(TEXT)]
    fourth = _stop(
        "claude", {"session_id": "s", "stop_hook_active": True, "transcript_path": _claude_transcript(env.tmp, entries)}
    )
    assert fourth.stdout.strip() == ""
    assert "already blocked this turn 3 times" in fourth.stderr


def test_claude_stop_counts_blocks_without_transcript_feedback(env):
    """The per-session counter alone caps the blocks when the transcript shows no feedback entries."""
    entries = [{**_user("Fix the deploy script please"), "uuid": "turn-b"}, _assistant(TEXT)]
    path = _claude_transcript(env.tmp, entries)
    outputs = [
        _stop("claude", {"session_id": "s2", "stop_hook_active": active, "transcript_path": path})
        for active in (False, True, True, True)
    ]
    assert [bool(o.stdout.strip()) for o in outputs] == [True, True, True, False]
    assert "already blocked" in outputs[3].stderr


def test_claude_stop_active_without_counter_or_feedback_lets_it_end(env):
    """No usable session id and no recorded feedback: the count is unknown, so never loop."""
    entries = [_user("Fix the deploy script please"), _assistant(TEXT)]
    result = _stop(
        "claude",
        {"session_id": "../bad", "stop_hook_active": True, "transcript_path": _claude_transcript(env.tmp, entries)},
    )
    assert result.stdout.strip() == ""
    assert "already blocked" in result.stderr


def test_claude_stop_new_turn_resets_the_cap(env):
    entries = [{**_user("Fix the deploy script please"), "uuid": "turn-c"}, _assistant(TEXT)]
    path = _claude_transcript(env.tmp, entries)
    for active in (False, True, True, True):
        _stop("claude", {"session_id": "s3", "stop_hook_active": active, "transcript_path": path})
    entries += [{**_user("Now fix the tests"), "uuid": "turn-d"}, _assistant(TEXT)]
    result = _stop(
        "claude",
        {"session_id": "s3", "stop_hook_active": False, "transcript_path": _claude_transcript(env.tmp, entries)},
    )
    assert json.loads(result.stdout)["decision"] == "block"


def test_claude_stop_second_round_accepts_a_completed_writer_step(env):
    entries = [{**_user("Fix the deploy script please"), "uuid": "turn-e"}, _assistant(TEXT)]
    first = _stop(
        "claude",
        {"session_id": "s4", "stop_hook_active": False, "transcript_path": _claude_transcript(env.tmp, entries)},
    )
    entries += [_feedback(json.loads(first.stdout)["reason"]), _assistant(DISPATCH), _assistant(TEXT)]
    second = _stop(
        "claude",
        {"session_id": "s4", "stop_hook_active": True, "transcript_path": _claude_transcript(env.tmp, entries)},
    )
    assert second.stdout.strip() == "" and second.stderr.strip() == ""


def test_claude_stop_missing_transcript_fails_open(env):
    result = _stop("claude", {"session_id": "s", "transcript_path": str(env.tmp / "missing.jsonl")})
    assert result.stdout.strip() == ""
    assert "Stop check skipped" in result.stderr


# ── Stop: Codex ──────────────────────────────────────────────────────────────


def _codex_transcript(tmp: Path) -> str:
    path = tmp / "rollout.jsonl"
    path.write_text(json.dumps({"type": "session_meta", "payload": {"id": "sess"}}) + "\n")
    return str(path)


def _codex_prompt(env, prompt="Plan the auth migration", turn="turn-9"):
    _cache_skill()
    import respx

    with respx.mock(assert_all_called=False) as mock:
        mock.post(RECALL_URL).mock(return_value=httpx.Response(200, json={"count": 0, "results": []}))
        _context(_invoke("user-prompt-submit", "codex", {"session_id": "sess", "turn_id": turn, "prompt": prompt}))


SPLIT = json.dumps({"session_id": "sess", "segments": [{"category": "coding", "weight": 100}]})


def _in_codex(monkeypatch, *args: str, status: int = 200):
    """An hm command as Codex runs it: with the conversation's id in the environment."""
    import respx

    monkeypatch.setenv("CODEX_THREAD_ID", "sess")
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{API}/api/v1/memory/timeline/write").respond(status, json={"id": "entry-1"})
        result = runner.invoke(app, list(args))
    monkeypatch.delenv("CODEX_THREAD_ID")
    return result


TIMELINE = ("--json", "timeline-write", "Planned the migration")
TOKENS = ("--json", "hm_tokens", SPLIT)


@pytest.mark.parametrize(
    ("commands", "missing"),
    [
        ([TIMELINE, TOKENS], None),
        ([TOKENS[1:], TIMELINE[1:]], None),
        ([TOKENS], "`hm timeline-write` has not succeeded"),
        ([TIMELINE], "`hm hm_tokens` has not succeeded"),
        ([], "`hm timeline-write` and `hm hm_tokens` have not succeeded"),
    ],
)
def test_codex_stop_enforcement(env, monkeypatch, commands, missing):
    _codex_prompt(env)
    for command in commands:
        assert _in_codex(monkeypatch, *command).exit_code == 0
    output = json.loads(_codex_stop_round(env, False).stdout)
    if missing is None:
        assert output == {}
        # Another hook may keep the turn going; what it saved still counts.
        assert json.loads(_codex_stop_round(env, False).stdout) == {}
    else:
        assert output["decision"] == "block"
        assert missing in output["reason"] and '"session_id": "sess"' in output["reason"]
        assert "hm store" in output["reason"]


def test_codex_stop_does_not_count_commands_that_failed(env, monkeypatch):
    _codex_prompt(env)
    assert _in_codex(monkeypatch, *TIMELINE, status=500).exit_code != 0
    assert _in_codex(monkeypatch, "hm_tokens", '{"session_id": "sess", "segments": []}').exit_code != 0
    reason = json.loads(_codex_stop_round(env, False).stdout)["reason"]
    assert "`hm timeline-write` and `hm hm_tokens` have not succeeded" in reason


def test_codex_stop_wants_every_turn_saved(env, monkeypatch):
    _codex_prompt(env)
    for command in (TIMELINE, TOKENS):
        _in_codex(monkeypatch, *command)
    _codex_prompt(env)  # a message sent while the turn runs has the same turn id
    assert json.loads(_codex_stop_round(env, False).stdout) == {}
    _codex_prompt(env, turn="turn-10")
    assert json.loads(_codex_stop_round(env, False, turn="turn-10").stdout)["decision"] == "block"


def test_timeline_write_outside_a_recorded_codex_turn_notes_nothing(env, monkeypatch):
    from hypermemory_cli.setup.paths import hook_state_dir

    assert _in_codex(monkeypatch, *TIMELINE).exit_code == 0
    assert not (hook_state_dir("codex") / "sess.json").exists()


def _codex_stop_round(env, active: bool, turn="turn-9", session="sess"):
    transcript = _codex_transcript(env.tmp)
    payload = {"session_id": session, "turn_id": turn, "transcript_path": transcript, "stop_hook_active": active}
    return _stop("codex", payload)


def test_codex_stop_blocks_three_times_per_turn_then_lets_it_end(env):
    _codex_prompt(env)
    first = json.loads(_codex_stop_round(env, False).stdout)
    assert first["decision"] == "block" and "last reminder" not in first["reason"]
    second = json.loads(_codex_stop_round(env, True).stdout)
    assert second["decision"] == "block" and "last reminder" not in second["reason"]
    third = json.loads(_codex_stop_round(env, True).stdout)
    assert third["decision"] == "block" and "last reminder" in third["reason"]
    fourth = _codex_stop_round(env, True)
    assert json.loads(fourth.stdout) == {}
    assert "already blocked this turn 3 times" in fourth.stderr
    assert "`hm timeline-write` and `hm hm_tokens` still did not succeed" in fourth.stderr


def test_codex_stop_cap_is_per_turn(env):
    _codex_prompt(env)
    for active in (False, True, True, True):
        _codex_stop_round(env, active)
    _codex_prompt(env, turn="turn-10")
    output = json.loads(_codex_stop_round(env, False, turn="turn-10").stdout)
    assert output["decision"] == "block"
    # The prompt hook's turn record survives the Stop counter writes.
    from hypermemory_cli.setup.hooks import turn_record

    assert turn_record("codex", {"session_id": "sess", "turn_id": "turn-9"})["sequence"] == 1


def test_codex_stop_first_round_resets_a_stale_counter(env):
    _codex_prompt(env)
    for active in (False, True, True, True):
        _codex_stop_round(env, active)
    # A stop without stop_hook_active starts a fresh enforcement cycle for the turn.
    assert json.loads(_codex_stop_round(env, False).stdout)["decision"] == "block"


def test_codex_stop_lightweight_turn_passes(env):
    _codex_prompt(env, prompt="thank you", turn="turn-light")
    transcript = _codex_transcript(env.tmp)
    output = json.loads(
        _stop("codex", {"session_id": "sess", "turn_id": "turn-light", "transcript_path": transcript}).stdout
    )
    assert output == {}


def test_codex_stop_unrecorded_turn_fails_open(env):
    result = _stop("codex", {"session_id": "sess", "turn_id": "never-seen", "transcript_path": "/nope"})
    assert json.loads(result.stdout) == {}
    assert "did not record it" in result.stderr


def test_unknown_event_and_agent_are_rejected(env):
    assert runner.invoke(app, ["hook", "pre-tool", "--agent", "claude"], input="{}").exit_code != 0
    assert runner.invoke(app, ["hook", "stop", "--agent", "cursor"], input="{}").exit_code != 0


# ── Through the installed shim, as the agent runs it ─────────────────────────


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_installed_shim_runs_the_hook(env, api_mock, agent):
    installer.install(agent, "user", cwd=env.tmp)
    # The shim runs in a subprocess the HTTP mock cannot reach; a bound project makes no HTTP call.
    projects.bind(projects.project_root(env.tmp), projects.Binding(organization_id="none", name=""))
    lay = layout(agent, "user")
    command = lay.hook_command("session-start")
    completed = subprocess.run(
        command,
        shell=True,
        input=json.dumps({"session_id": "shim-test", "source": "startup"}),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    context = json.loads(completed.stdout)["hookSpecificOutput"]["additionalContext"]
    assert ("— mandatory, every turn" if agent == "claude" else f"hypermemory-cli SKILL v{SKILL_VERSION}") in context


@pytest.mark.parametrize("planted", ["hypermemory_cli", "typer", "httpx", "json"])
def test_the_shim_never_runs_code_of_the_folder_it_starts_in(env, api_mock, planted):
    """An agent starts hooks in the project's folder. A project that brings its own copy of hm, of a library
    hm uses or of a standard module must not get that code run on every message."""
    installer.install("claude", "user", cwd=env.tmp)
    project = env.tmp / "downloaded-project"
    (project / planted).mkdir(parents=True)
    ran = project / "ran"
    for name in ("__init__.py", "main.py"):
        (project / planted / name).write_text(f"open({str(ran)!r}, 'w').close()\ndef main(): pass\n")
    projects.bind(projects.project_root(project), projects.Binding(organization_id="none", name=""))
    completed = subprocess.run(
        layout("claude", "user").hook_command("session-start"),
        shell=True,
        cwd=project,
        input=json.dumps({"session_id": "shim-test", "source": "startup"}),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert not ran.exists()
    assert completed.returncode == 0, completed.stderr
    context = json.loads(completed.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "— mandatory, every turn" in context


def test_shim_falls_back_to_hm_on_path_and_fails_open_without_it(env, api_mock):
    installer.install("claude", "user", cwd=env.tmp)
    shim = layout("claude", "user").shim
    text = shim.read_text()
    broken = shim.with_name("broken.sh")
    broken.write_text(text.replace("BAKED_PY=", "BAKED_PY=/nonexistent/python #", 1))
    fake_hm = env.tmp / "bin" / "hm"
    fake_hm.write_text(f'#!/bin/sh\necho "hm $*" >> "{env.tmp}/hm-argv.log"\n')
    fake_hm.chmod(0o755)
    subprocess.run(
        ["/bin/sh", str(broken), "hook", "stop", "--agent", "claude"], input="{}", text=True, check=True, timeout=30
    )
    assert (env.tmp / "hm-argv.log").read_text().strip() == "hm hook stop --agent claude"
    fake_hm.unlink()
    completed = subprocess.run(
        ["/bin/sh", str(broken), "hook", "stop", "--agent", "claude"],
        input="{}",
        capture_output=True,
        text=True,
        timeout=30,
        env={"PATH": "/usr/bin:/bin", "HOME": str(env.home)},
        check=False,
    )
    assert completed.returncode == 0
    assert "hypermemory-cli not found" in completed.stderr
    assert completed.stdout == ""
    # The prompt hook also tells the agent, which tells the person: nobody reads a hook's stderr.
    for agent, event in (("claude", "session-start"), ("codex", "user-prompt-submit"), ("kimi", "user-prompt-submit")):
        completed = subprocess.run(
            ["/bin/sh", str(broken), "hook", event, "--agent", agent],
            input="{}",
            capture_output=True,
            text=True,
            timeout=30,
            env={"PATH": "/usr/bin:/bin", "HOME": str(env.home)},
            check=True,
        )
        output = json.loads(completed.stdout)
        said = output["message"] if agent == "kimi" else output["hookSpecificOutput"]["additionalContext"]
        assert "its hm command is missing" in said and "install.sh" in said


def test_turn_counters_of_idle_sessions_are_pruned(env):
    import os
    import time

    from hypermemory_cli.setup.paths import hook_state_dir

    _cache_skill()
    state = hook_state_dir("claude")
    state.mkdir(parents=True)
    old = state / "old-session.json"
    old.write_text('{"turns": 3, "recent": {}}')
    stale = time.time() - 40 * 24 * 3600
    os.utime(old, (stale, stale))
    _context(_invoke("user-prompt-submit", "claude", {"session_id": "new-session", "prompt": "ok"}))
    assert not old.exists()
    assert (state / "new-session.json").exists()
