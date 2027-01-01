"""What only the person can do, set apart from what hm does by itself.

Every task looks the same: a line, a title, numbered steps and a question to answer with y or n. On a no, hm says why
it matters and waits for Return. Where hm can see whether it was done, it looks, and never takes a y for it.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass

import typer

from . import output

LINE = "-" * 63


@dataclass(frozen=True)
class Task:
    title: str
    steps: tuple[str, ...]
    why: str  # what does not work until it is done
    other_way: str = ""  # a second way to do the same
    done: Callable[[], bool | None] | None = None  # whether it is done; None when hm cannot tell


def person_is_here() -> bool:
    """Whether somebody at a terminal sees the task and can answer."""
    return sys.stdin.isatty() and sys.stdout.isatty() and not output.json_mode()


def _show(task: Task) -> None:
    typer.echo(f"\n{LINE}")
    typer.echo(typer.style(f"YOUR TURN: {task.title}", bold=True))
    typer.echo("")
    for number, step in enumerate(task.steps, start=1):
        typer.echo(f"  {number}. {step}")
    if task.other_way:
        typer.echo(f"\n  {task.other_way}")
    typer.echo("")


def _answer(question: str) -> str | None:
    """What was typed; None when the input ended, so nothing more can be asked."""
    try:
        return input(question).strip().lower()
    except EOFError:
        typer.echo("")
        return None


def ask_yes_no(question: str) -> bool | None:
    """The person's yes or no; None when the input ended."""
    while True:
        answer = _answer(question)
        if answer is None:
            return None
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        typer.echo("Please type y or n, then press Return.")


def _seen(task: Task) -> bool | None:
    return task.done() if task.done is not None else None


def _ask(task: Task) -> bool:
    said = ask_yes_no("Have you done this? (y/n): ")
    if said is None:
        return False
    if said:
        if _seen(task) is not False:
            return True
        typer.echo("\nIt does not look done yet.")
    typer.echo(f"\nWhy this is needed: {task.why}\n")
    if _answer("Follow the steps above, then press Return once it is done. ") is None:
        return False
    if _seen(task) is not False:
        return True
    typer.echo("\nIt still does not look done. You can do it later: the steps stay the same.")
    return False


def hand_over(task: Task) -> bool:
    """Give the person a task; whether it is done. With nobody to answer it is only shown, and counts as not done."""
    _show(task)
    finished = _ask(task) if person_is_here() else False
    typer.echo(f"{LINE}\n")
    return finished
