"""`hm weekly-summary`: what the Friday job in Claude runs, and turning that job on or off.

The server picks the week, gives the instructions, checks the answer, draws the email and sends it. Claude reads the
week and writes the texts. `hm` only carries them, and keeps nothing: each command asks the server again. The
fingerprint names the entries an answer was written from, so the server notices when they changed in between.
"""

from __future__ import annotations

import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

import typer

from .. import output
from ..errors import ExitCode, HyperMemoryError
from . import _client, _out, app, parse_json_option

# Claude Code shows a command's output up to 30,000 characters and moves a longer one to a file. Pages stay below.
PAGE_CHARS = 24_000
# The pauses between tries to send, in seconds: together with the tries they fit into the two minutes that Claude
# Code gives a command.
SEND_PAUSES = (5.0, 15.0)
_ZONE_NAME = re.compile(r"[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*")

# Shown in the help only once everybody who pays can have the summary. Until then it is for the accounts it was
# opened for, and the others would only read that they cannot have it.
weekly_app = typer.Typer(
    name="weekly-summary",
    help="Your week, written by Claude on Fridays and sent to you as an email.",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
app.add_typer(weekly_app, hidden=True)


def _zone_in(path: str) -> str | None:
    """Europe/Oslo from /usr/share/zoneinfo/Europe/Oslo, in any of the places a system keeps them."""
    _, found, name = path.partition("zoneinfo/")
    return name if found and _ZONE_NAME.fullmatch(name) else None


def computer_time_zone() -> str | None:
    """The name of this computer's time zone; None where the system does not say it, as on Windows.

    The server uses it only for somebody whose own it does not know, and says so when it needs one.
    """
    configured = os.environ.get("TZ", "").lstrip(":")
    if "/" in configured and not configured.startswith("/") and _ZONE_NAME.fullmatch(configured):
        return configured
    try:
        return _zone_in(os.path.realpath("/etc/localtime"))
    except OSError:
        return None


def pages(entries: list[str]) -> list[list[str]]:
    """The entries in order, in pages that Claude sees whole. An entry is never divided."""
    found: list[list[str]] = []
    size = 0
    for entry in entries:
        if not found or size + len(entry) + 1 > PAGE_CHARS:
            found.append([])
            size = 0
        found[-1].append(entry)
        size += len(entry) + 1
    return found


def _how_to(data: dict[str, Any], count: int) -> str:
    """How Claude does with hm what the server's instructions ask for."""
    mark = f"--fingerprint {data['fingerprint']}"
    week = data["week"]
    return f"""\
# The Weekly Summary of {week["name"]}

The person turned this job on. Nobody is here to answer while it runs, so ask nothing, also not which organization
this project belongs to: the job reads only the person's own memory. Do it yourself, without other agents. Run every
`hm` command on its own, without a pipe or a second command.

- Read the week: `hm weekly-summary entries 1 {mark}`, and so on to page {count} of {count}. Read every page.
- Hand in an answer to be checked: write it as JSON to a file answer.json in your scratchpad or temporary folder, then
  `hm weekly-summary check FILE {mark}`. Correct the same file and check again.
- Search from before this week: `hm timeline --query "word" --end {week["start"]} --limit 20`.
- Send: `hm weekly-summary send FILE {mark}`. It tries three times by itself. When it still ends with an error that
  the email could not be sent, run it once more. When it says that the week changed, begin again with `hm weekly-summary start`.
- At the end, save this conversation as your memory rules say, but only whether the summary went out. Leave out its
  texts and findings: the memories they come from are saved already.
- Your last message is one sentence: that the summary is on its way, or why not.

The instructions of HyperMemory follow.

{data["instructions"].strip()}
"""


def _local(moment: str) -> str:
    """A moment of the server's, on this computer's clock."""
    return datetime.fromisoformat(moment.replace("Z", "+00:00")).astimezone().strftime("%A, %B %d, %H:%M")


def _nothing_to_do(data: dict[str, Any]) -> str:
    """Why there is no summary to write now; the job ends here."""
    lines = [f"No Weekly Summary to write now: {data['message']}"]
    if data.get("next_at"):
        lines.append(f"The next one can be written from {_local(data['next_at'])}.")
    lines.append("The job ends here. Say this in one sentence, and save nothing about it but that.")
    return "\n".join(lines)


def _week() -> dict[str, Any]:
    """The server's answer to whether there is a summary to write now."""
    return _client().weekly_summary(computer_time_zone())


def _ready_week(fingerprint: str) -> dict[str, Any]:
    """The week with this fingerprint, or an error that says what is different now."""
    data = _week()
    if data["state"] != "ready":
        raise HyperMemoryError(data["message"], exit_code=ExitCode.REJECTED, code=data["state"])
    if data["fingerprint"] != fingerprint:
        raise HyperMemoryError(
            "The entries of the week changed since they were read. Begin again with `hm weekly-summary start`.",
            exit_code=ExitCode.REJECTED,
            code="week_changed",
        )
    return data


_Fingerprint = Annotated[str, typer.Option("--fingerprint", help="The one that `hm weekly-summary start` gave.")]
_AnswerFile = Annotated[Path, typer.Argument(help="The answer, as a JSON file.", metavar="FILE", show_default=False)]


def _read_answer(file: Path) -> dict[str, Any]:
    return parse_json_option(f"@{file}", "FILE", expect=dict)


@weekly_app.command()
def start() -> None:
    """For Claude: whether there is a summary to write now, and how."""
    data = _week()
    if output.json_mode():
        _out(data)
    elif data["state"] == "ready":
        typer.echo(_how_to(data, len(pages(data["entries"]))))
    else:
        typer.echo(_nothing_to_do(data))


@weekly_app.command()
def entries(
    page: Annotated[int, typer.Argument(min=1, help="Which page, from 1.", show_default=False)],
    fingerprint: _Fingerprint,
) -> None:
    """For Claude: one page of what was saved in the week."""
    found = pages(_ready_week(fingerprint)["entries"])
    if page > len(found):
        raise typer.BadParameter(f"the week has {len(found)} pages", param_hint="PAGE")
    if output.json_mode():
        _out({"page": page, "pages": len(found), "entries": found[page - 1]})
        return
    typer.echo("\n".join(found[page - 1]))
    typer.echo(f"\n(page {page} of {len(found)})")


def _say_problems(problems: list[str]) -> None:
    typer.echo("problems:" if problems else "problems: none")
    for problem in problems:
        typer.echo(f"- {problem}")


@weekly_app.command()
def check(file: _AnswerFile, fingerprint: _Fingerprint) -> None:
    """For Claude: what is wrong with an answer, and what the sorted week shows over time."""
    answer = _read_answer(file)
    data = _client().weekly_summary_check(answer, fingerprint, computer_time_zone())
    if output.json_mode():
        _out(data)
        return
    _say_problems(data["problems"])
    if not data["complete"]:
        typer.echo("The texts are still missing. Once the sorting has no problems, write them.")
    if data.get("times"):
        typer.echo(f"\ntimes:\n{data['times']}")


def _can_pass(error: HyperMemoryError) -> bool:
    """Whether the same request can succeed a little later."""
    return error.exit_code in (ExitCode.SERVER, ExitCode.NETWORK)


def _send(answer: dict[str, Any], fingerprint: str) -> dict[str, Any]:
    """Send, and try again after a fault that can pass. The server never sends the same week twice."""
    client, zone = _client(), computer_time_zone()
    pauses = list(SEND_PAUSES)
    while True:
        try:
            return client.weekly_summary_send(answer, fingerprint, zone)
        except HyperMemoryError as error:
            if not pauses or not _can_pass(error):
                raise
            output.info(f"Not sent yet ({error.code}). Trying again in {pauses[0]:g} seconds.")
        time.sleep(pauses.pop(0))


@weekly_app.command()
def send(file: _AnswerFile, fingerprint: _Fingerprint) -> None:
    """For Claude: have the email made and sent to the person's own address."""
    data = _send(_read_answer(file), fingerprint)
    if output.json_mode():
        _out(data)
    elif data["sent"]:
        typer.echo("The Weekly Summary is on its way.")
    else:
        typer.echo("Not sent, because the answer is not right yet.")
        _say_problems(data["problems"])
    if not data["sent"]:
        raise typer.Exit(int(ExitCode.REJECTED))


@weekly_app.command()
def on() -> None:
    """Have Claude write your week every Friday at 4 pm."""
    from ..setup import weekly_job

    if not weekly_job.has_desktop_app():
        raise HyperMemoryError("The Friday job needs the Claude desktop app, which is not on this computer.")
    data = _week()
    if data["state"] in weekly_job.NOT_FOR_THEM:
        raise HyperMemoryError(data["message"], exit_code=ExitCode.FORBIDDEN, code=data["state"])
    weekly_job.say_yes(is_on=data["state"] != "off")


@weekly_app.command()
def off() -> None:
    """Stop asking Claude to add the Friday job."""
    from ..setup import weekly_job

    weekly_job.remember(weekly_job.NO)
    typer.echo("Claude will not add the Friday job.")
    if weekly_job.in_claude():
        typer.echo(f"To delete it, open Scheduled in the Claude app and delete {weekly_job.TITLE}.")
    typer.echo(f"The email itself is turned off at {weekly_job.SETTINGS_PAGE}")
