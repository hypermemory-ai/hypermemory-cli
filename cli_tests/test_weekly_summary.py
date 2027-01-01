"""The Weekly Summary: the commands of the Friday job, and how the job gets into the Claude app.

The week in here is made up, and the server is a mock."""

# ruff: noqa: F811  (pytest fixtures are imported from setup_env)

from __future__ import annotations

import json

import httpx
import pytest

from hypermemory_cli import tasks
from hypermemory_cli.commands import weekly_summary
from hypermemory_cli.main import app
from hypermemory_cli.setup import content, doctor, hooks, weekly_job

from .conftest import make_runner
from .setup_env import API, api_mock, env, real_config_untouched  # noqa: F401  (fixtures)

runner = make_runner()
URL = f"{API}/api/v1/memory/weekly-summary"
LINES = [f"{n} | Fri 25 Dec 16:{n % 60:02} | The bakery's order page shows cake number {n}" for n in range(1, 901)]
READY = {
    "state": "ready",
    "week": {"name": "Dec 25 to Jan 1", "start": "2026-12-25T15:00:00.000Z", "end": "2027-01-01T15:00:00.000Z"},
    "instructions": "# Write the person's week\n\nRead every line.",
    "entries": LINES,
    "fingerprint": "f" * 64,
}
MARK = ("--fingerprint", READY["fingerprint"])


def _closed(state: str, next_at: str | None = None) -> dict:
    return {"state": state, "message": f"Because of {state}.", "next_at": next_at}


def _run(*argv: str, code: int = 0):
    result = runner.invoke(app, ["weekly-summary", *argv])
    assert result.exit_code == code, result.output + result.stderr
    return result


@pytest.fixture
def server(env, api_mock):
    """The week as the server gives it; a test replaces the answer where it needs another one."""
    api_mock.get(url__startswith=URL).mock(return_value=httpx.Response(200, json=READY))
    return api_mock


@pytest.fixture
def answer(env):
    path = env.tmp / "answer.json"
    path.write_text(json.dumps({"projects": [{"name": "Bakery"}]}))
    return str(path)


# ── What Claude runs ─────────────────────────────────────────────────────────


def test_start_gives_the_instructions_and_every_command_that_is_needed(server):
    said = _run("start").stdout
    assert said.index("hm weekly-summary entries 1") < said.index("# Write the person's week")
    count = len(weekly_summary.pages(LINES))
    assert count > 1 and f"page {count} of {count}" in said
    for command in ("entries 1", "check FILE", "send FILE"):
        assert f"`hm weekly-summary {command} --fingerprint {READY['fingerprint']}`" in said
    assert f"--end {READY['week']['start']}" in said


def test_every_command_of_the_job_runs_without_a_question():
    """On a Friday nobody is there to allow one."""
    for command in ("start", "entries", "check", "send", "off"):
        assert f"Bash(hm weekly-summary {command} *)" in content.CLAUDE_ALLOW
    assert not any("weekly-summary on" in rule for rule in content.CLAUDE_ALLOW)
    assert "weekly-summary" not in content.codex_rules()


def test_the_pages_hold_every_entry_once_and_claude_sees_each_page_whole(server):
    count = len(weekly_summary.pages(LINES))
    texts = [_run("entries", str(page), *MARK).stdout for page in range(1, count + 1)]
    assert [line for text in texts for line in text.splitlines() if " | " in line] == LINES
    assert all(len(text) < 30_000 for text in texts)
    assert _run("entries", str(count + 1), *MARK, code=2)


def test_an_entry_longer_than_a_page_is_not_divided():
    long = "x" * (weekly_summary.PAGE_CHARS + 5)
    assert weekly_summary.pages(["a", long, "b"]) == [["a"], [long], ["b"]]


def test_entries_of_a_week_that_changed_are_refused(server):
    assert "changed since they were read" in _run("entries", "1", "--fingerprint", "old", code=6).stderr


@pytest.mark.parametrize("state", ["already_sent", "off", "quiet_week", "not_now"])
def test_start_ends_the_job_when_there_is_nothing_to_write(server, state):
    server.get(url__startswith=URL).mock(
        return_value=httpx.Response(200, json=_closed(state, "2027-01-08T15:00:00.000Z"))
    )
    said = _run("start").stdout
    assert f"Because of {state}." in said and "The job ends here." in said and "January 08" in said


def test_check_says_what_is_wrong_and_when_things_happened(server, answer):
    route = server.post(f"{URL}/check").mock(
        return_value=httpx.Response(
            200, json={"problems": ["entry 7 is in no subject"], "complete": False, "times": "Bakery: 3 days"}
        )
    )
    said = _run("check", answer, *MARK).stdout
    assert "- entry 7 is in no subject" in said and "texts are still missing" in said and "Bakery: 3 days" in said
    sent = json.loads(route.calls.last.request.content)
    assert sent["answer"] == {"projects": [{"name": "Bakery"}]} and sent["fingerprint"] == READY["fingerprint"]


def test_send_sends_the_answer(server, answer):
    server.post(URL).mock(return_value=httpx.Response(200, json={"sent": True, "problems": []}))
    assert _run("send", answer, *MARK).stdout == "The Weekly Summary is on its way.\n"


def test_an_answer_with_problems_is_not_sent_and_the_command_fails(server, answer):
    server.post(URL).mock(return_value=httpx.Response(200, json={"sent": False, "problems": ["the texts are missing"]}))
    assert "- the texts are missing" in _run("send", answer, *MARK, code=6).stdout


def test_sending_tries_again_after_a_fault_that_can_pass(server, answer, monkeypatch):
    pauses = []
    monkeypatch.setattr(weekly_summary.time, "sleep", pauses.append)
    fault = httpx.Response(502, json={"error": "email_not_sent", "detail": "The email could not be sent."})
    route = server.post(URL).mock(side_effect=[fault, httpx.Response(200, json={"sent": True, "problems": []})])
    _run("send", answer, *MARK)
    assert route.call_count == 2 and pauses == [5.0]
    route.mock(side_effect=None, return_value=fault)
    assert "could not be sent" in _run("send", answer, *MARK, code=8).stderr


def test_a_refusal_is_not_tried_again(server, answer):
    refusal = httpx.Response(
        409, json={"error": "already_sent", "detail": "The summary of this week was sent already."}
    )
    route = server.post(URL).mock(return_value=refusal)
    assert "sent already" in _run("send", answer, *MARK, code=6).stderr
    assert route.call_count == 1


def test_the_time_zone_goes_along_where_the_computer_says_it(server, monkeypatch):
    monkeypatch.setenv("TZ", "Europe/Oslo")
    _run("start")
    assert server.calls.last.request.url.params["time_zone"] == "Europe/Oslo"
    monkeypatch.setenv("TZ", "")
    monkeypatch.setattr(weekly_summary.os.path, "realpath", lambda _path: "C:\\nowhere")
    _run("start")
    assert "time_zone" not in server.calls.last.request.url.params


@pytest.mark.parametrize(
    ("path", "name"),
    [
        ("/var/db/timezone/zoneinfo/Europe/Oslo", "Europe/Oslo"),
        ("/usr/share/zoneinfo/America/Argentina/Ushuaia", "America/Argentina/Ushuaia"),
        ("/usr/share/zoneinfo/Etc/GMT+5", "Etc/GMT+5"),
        ("/etc/localtime", None),
    ],
)
def test_the_zone_is_read_from_where_the_system_keeps_it(path, name):
    assert weekly_summary._zone_in(path) == name


# ── How the job gets into the Claude app ─────────────────────────────────────


@pytest.fixture
def claude_app(env, server, monkeypatch):
    """Claude Code set up with hm, and the desktop app on this computer."""
    env.claude.mkdir()
    folder = env.home / "claude-app"
    folder.mkdir()
    monkeypatch.setattr(weekly_job.claude_plugin, "desktop_config", lambda: folder / "claude_desktop_config.json")
    result = runner.invoke(app, ["setup", "claude"])
    assert result.exit_code == 0 and "Weekly Summary" not in result.output  # nobody is there to answer
    return env


def _person(monkeypatch, *answers: str) -> list[str]:
    """A person at a terminal who types these answers; what they were asked."""
    asked, left = [], list(answers)

    def reply(question: str) -> str:
        asked.append(question)
        return left.pop(0)

    monkeypatch.setattr(tasks, "person_is_here", lambda: True)
    monkeypatch.setattr(weekly_job, "person_is_here", lambda: True)
    monkeypatch.setattr("builtins.input", reply)
    return asked


def _end_of_setup() -> str:
    result = runner.invoke(app, ["next-steps"])
    assert result.exit_code == 0, result.output
    return result.stdout


def _add_to_claude(env) -> None:
    folder = env.claude / "scheduled-tasks" / weekly_job.TASK_ID
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nname: x\n---\n")


def _start_of_conversation() -> str:
    return hooks.session_start("claude", {}).output["hookSpecificOutput"]["additionalContext"]


def test_a_yes_has_claude_add_the_job_until_it_is_there(claude_app, monkeypatch):
    asked = _person(monkeypatch, "y")
    assert "Friday job is not in the Claude app yet" in _end_of_setup()
    assert asked == ["Do you want it? (y/n): "]
    said = _start_of_conversation()
    for part in ("create_scheduled_task", weekly_job.TASK_ID, f'"{weekly_job.SCHEDULE}"', weekly_job.PROMPT):
        assert part in said
    assert len(said) <= content.CLAUDE_CONTEXT_LIMIT
    _add_to_claude(claude_app)
    assert "create_scheduled_task" not in _start_of_conversation()


def test_the_question_comes_only_once(claude_app, monkeypatch):
    asked = _person(monkeypatch, "n")
    assert "hm weekly-summary on" in _end_of_setup()
    _end_of_setup()
    assert len(asked) == 1 and "create_scheduled_task" not in _start_of_conversation()


def test_input_that_ends_is_no_answer(claude_app, monkeypatch):
    def ended(_question: str) -> str:
        raise EOFError

    _person(monkeypatch)
    monkeypatch.setattr("builtins.input", ended)
    _end_of_setup()
    assert not weekly_job.wanted() and not (claude_app.hm_dir / "weekly-summary.json").exists()


@pytest.mark.parametrize("state", sorted(weekly_job.NOT_FOR_THEM))
def test_nobody_is_asked_about_a_summary_they_cannot_have(claude_app, server, monkeypatch, state):
    server.get(url__startswith=URL).mock(return_value=httpx.Response(200, json=_closed(state)))
    assert _person(monkeypatch) == [] and "Weekly Summary" not in _end_of_setup()
    assert f"Because of {state}." in _run("on", code=4).stderr and not weekly_job.wanted()


def test_an_older_server_has_nothing_to_offer_and_a_broken_one_is_named(claude_app, server, monkeypatch):
    _person(monkeypatch)
    server.get(url__startswith=URL).mock(return_value=httpx.Response(404, json={"detail": "Not Found"}))
    assert "Weekly Summary" not in _end_of_setup()
    server.get(url__startswith=URL).mock(return_value=httpx.Response(500, json={"detail": "broken"}))
    assert "could not check whether you can have the Weekly Summary" in _end_of_setup()


def test_without_the_desktop_app_there_is_no_job(claude_app, monkeypatch):
    monkeypatch.setattr(weekly_job.claude_plugin, "desktop_config", lambda: claude_app.home / "none" / "x.json")
    assert _person(monkeypatch) == [] and "Weekly Summary" not in _end_of_setup()
    assert "needs the Claude desktop app" in _run("on", code=1).stderr


def test_somebody_who_has_the_email_off_turns_it_on_in_settings(claude_app, server, monkeypatch):
    """That page says what becomes of the texts, so the yes to the email is given there."""
    route = server.get(url__startswith=URL)
    route.mock(side_effect=[httpx.Response(200, json=_closed("off")), httpx.Response(200, json=READY)])
    asked = _person(monkeypatch, "y", "y")
    said = _end_of_setup()
    assert weekly_job.SETTINGS_PAGE in said and asked[-1] == "Have you done this? (y/n): "
    assert "does not look done" not in said and weekly_job.wanted()


def test_off_and_on_by_hand(claude_app):
    assert "Friday job is not in the Claude app yet" in _run("on").stdout and weekly_job.wanted()
    _add_to_claude(claude_app)
    assert "in the Claude app already" in _run("on").stdout
    assert f"delete {weekly_job.TITLE}" in _run("off").stdout and not weekly_job.wanted()


def test_doctor_says_whether_the_job_is_there(claude_app):
    assert doctor._weekly_checks() == []
    weekly_job.remember(weekly_job.YES)
    assert [check.status for check in doctor._weekly_checks()] == ["warn"]
    _add_to_claude(claude_app)
    assert [check.status for check in doctor._weekly_checks()] == ["pass"]


def test_an_unreadable_answer_does_not_stop_a_conversation(claude_app):
    (claude_app.hm_dir / "weekly-summary.json").write_text("{broken")
    result = hooks.session_start("claude", {})
    assert "HyperMemory is active" in result.output["hookSpecificOutput"]["additionalContext"]
    assert any("Weekly Summary job could not be checked" in note for note in result.notes)


def test_uninstalling_forgets_the_answer_and_names_the_job(claude_app):
    weekly_job.remember(weekly_job.YES)
    _add_to_claude(claude_app)
    result = runner.invoke(app, ["uninstall", "--yes"])
    assert result.exit_code == 0, result.output
    assert "delete it there, under Scheduled" in result.stdout
    assert not (claude_app.hm_dir / "weekly-summary.json").exists()
