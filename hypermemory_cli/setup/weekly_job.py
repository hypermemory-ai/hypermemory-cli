"""The Friday job of the Weekly Summary: whether the person wants it, and how it gets into the Claude app.

On Fridays at four, Claude writes what the person's week added up to, and HyperMemory sends it to them as an email
(see hypermemory_cli.commands.weekly_summary). The Claude app has no way for another program to add a job: only the
person, or Claude with a tool of the app. So `hm setup` asks the person once, and the hook at the start of a
conversation has Claude add the job. A job needs the desktop app, open on this computer.

https://code.claude.com/docs/en/desktop-scheduled-tasks
"""

from __future__ import annotations

import json

import typer

from ..tasks import LINE, Task, ask_yes_no, hand_over, person_is_here
from . import api, claude_plugin
from .fileops import atomic_write, read_json_object
from .paths import claude_dir, hm_config_dir

TASK_ID = "hypermemory-weekly-summary"
TITLE = "HyperMemory Weekly Summary"
DESCRIPTION = "Writes what your week added up to, from your HyperMemory, and has it sent to you as an email."
# Fridays at four, where the computer is. The Claude app starts a job up to a quarter of an hour late.
SCHEDULE = "0 16 * * 5"
# All the job itself says: what to do comes from `hm` and the server each time, so an update never has to touch it.
PROMPT = (
    "Write my HyperMemory Weekly Summary. Run `hm weekly-summary start` in the shell and follow what it prints, to "
    "the end. Nobody is here to answer, so ask nothing."
)

SETTINGS_PAGE = "https://app.hypermemory.io/settings#email-preferences"
REQUEST_TIMEOUT = 30.0

YES, NO = "yes", "no"

# What the server says to somebody who cannot have the summary. They are not asked about it.
NOT_FOR_THEM = frozenset({"sending_not_set_up", "account_unknown", "not_offered", "plan_required", "shared_memory"})

HOW_IT_GETS_THERE = "Claude adds it when you start a new conversation in the Code tab of the Claude desktop app."

# What the hook tells Claude while the job is missing.
INSTRUCTION = (
    "HyperMemory Weekly Summary: in `hm setup` the user said yes to a job in the Claude app that writes it every "
    "Friday at 4 pm. It is not there yet. If you have the tool create_scheduled_task of the Claude app (it may be "
    "deferred, and its full name may have a prefix), and a person started this conversation, call it once before "
    f'other work, with taskId "{TASK_ID}", title "{TITLE}", description "{DESCRIPTION}", cronExpression '
    f'"{SCHEDULE}" and exactly this prompt: "{PROMPT}" Then tell the user in one sentence that the job runs on '
    "Fridays at 4 pm while the Claude app is open. If they decline it, run `hm weekly-summary off`. Without that tool, "
    "or in a scheduled run, do nothing about it and do not mention it."
)


def remember(answer: str) -> None:
    """Keep the answer, so that an update does not ask again."""
    atomic_write(hm_config_dir() / "weekly-summary.json", json.dumps({"friday_job": answer}, indent=2) + "\n")


def _answer() -> str | None:
    """YES or NO; None when the person was never asked."""
    answer = (read_json_object(hm_config_dir() / "weekly-summary.json") or {}).get("friday_job")
    return answer if answer in (YES, NO) else None


def wanted() -> bool:
    return _answer() == YES


def in_claude() -> bool:
    """Whether the Claude app was given the job. Its folder stays when the person deletes the job there, so a job
    somebody deleted never comes back by itself."""
    return (claude_dir() / "scheduled-tasks" / TASK_ID / "SKILL.md").is_file()


def is_missing() -> bool:
    """Whether the person said yes and the Claude app does not have the job yet."""
    return wanted() and not in_claude()


def has_desktop_app() -> bool:
    """Whether the Claude desktop app was ever opened on this computer: it makes this folder for itself."""
    return claude_plugin.desktop_config().parent.is_dir()


def _state() -> str:
    """What the server says about this person's summary now."""
    cfg, problem = api.load_credentials()
    if cfg is None:
        raise api.ApiError("auth", problem)
    data = api.call(cfg, "GET", "/weekly-summary", timeout=REQUEST_TIMEOUT)
    state = data.get("state") if isinstance(data, dict) else None
    if not isinstance(state, str):
        raise api.ApiError("http", "the answer about the Weekly Summary has no state")
    return state


def _is_on() -> bool | None:
    """Whether the email is turned on in Settings; None when the server cannot be asked."""
    try:
        return _state() != "off"
    except api.ApiError:
        return None


def turn_on_task() -> Task:
    """The choice in Settings, where the person also reads what becomes of their texts."""
    return Task(
        title="turn on the Weekly Summary email",
        steps=(f"Open {SETTINGS_PAGE}", "Turn on Weekly Summary, under Email preferences."),
        why="HyperMemory sends this email only to people who turned it on there.",
        done=_is_on,
    )


def say_yes(*, is_on: bool) -> None:
    """The person wants the job: keep that, and hand over what only they can do."""
    remember(YES)
    if not is_on:
        hand_over(turn_on_task())
    typer.echo(
        "The Friday job is in the Claude app already."
        if in_claude()
        else f"The Friday job is not in the Claude app yet. {HOW_IT_GETS_THERE}"
    )


def offer() -> None:
    """Ask once whether the person wants it: only somebody who can have it, and only where a job can run."""
    if _answer() is not None or not person_is_here() or not has_desktop_app():
        return
    try:
        state = _state()
    except api.ApiError as exc:
        # A server that does not know the summary has nothing to offer. Anything else is worth a word.
        if exc.status != 404:
            typer.echo(f"  note: could not check whether you can have the Weekly Summary: {exc}")
        return
    if state in NOT_FOR_THEM:
        return
    typer.echo(f"\n{LINE}")
    typer.echo(typer.style("Your Weekly Summary", bold=True))
    typer.echo(
        "\n  Every Friday at 4 pm Claude can write what your week added up to, from your\n"
        "  memories, and HyperMemory sends it to you as an email. The Claude desktop app\n"
        "  has to be open. It uses about 200,000 tokens of your Claude plan each week.\n"
    )
    said = ask_yes_no("Do you want it? (y/n): ")
    if said:
        say_yes(is_on=state != "off")
    elif said is False:
        remember(NO)
        typer.echo("If you change your mind: hm weekly-summary on")
    typer.echo(f"{LINE}\n")


def forget() -> str | None:
    """Drop the answer when hm is uninstalled; what is left for the person, whose job no program can delete."""
    (hm_config_dir() / "weekly-summary.json").unlink(missing_ok=True)
    return f"If the job {TITLE} is still in the Claude app, delete it there, under Scheduled." if in_claude() else None
