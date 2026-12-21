"""Every usual way to ask a command-line tool for help works, and the help page stays in order."""

from __future__ import annotations

import pytest

from hypermemory_cli import __version__
from hypermemory_cli.commands import guide
from hypermemory_cli.main import app

from .conftest import make_runner

runner = make_runner()


def _text(*argv: str) -> str:
    result = runner.invoke(app, list(argv))
    assert result.exit_code == 0, result.output
    return result.stdout.rstrip()


def test_every_way_to_ask_for_help_gives_the_same_page():
    page = _text("--help")
    assert "Start here" in page and "hm setup all" in page and guide.DOCS in page
    assert _text("-h") == page and _text("help") == page


@pytest.mark.parametrize("argv", [["recall"], ["org"], ["org", "use"], ["help"]])
def test_help_explains_one_command(argv):
    page = _text(*argv, "--help")
    assert f"Usage: hm {' '.join(argv)}" in page
    assert _text("help", *argv) == page and _text(*argv, "-h") == page


def test_help_for_a_wrong_name_suggests_the_right_one():
    result = runner.invoke(app, ["help", "recal"])
    assert result.exit_code == 2 and "Did you mean 'recall'" in result.stderr
    result = runner.invoke(app, ["help", "recall", "x"])
    assert result.exit_code == 2 and "no commands of its own" in result.stderr


def test_examples_keep_their_lines():
    assert "Examples\n  hm doctor\n  hm doctor --json" in _text("help", "doctor")


def test_the_manual_has_every_command_that_people_can_see():
    manual = _text("man")
    for name in guide.ORDER:
        assert f"Usage: hm {name} " in manual, name
    assert "Usage: hm org use " in manual and "Exit codes" in manual
    assert "Usage: hm hook " not in manual  # only for the agents
    assert "Usage: hm recall " not in _text("man", "org")


def test_the_manual_opens_in_a_pager_for_a_person(monkeypatch):
    shown = []
    monkeypatch.setattr("pydoc.pager", shown.append)
    monkeypatch.setattr(guide, "_is_terminal", lambda _stream: True)
    assert _text("man", "recall") == "" and "Usage: hm recall " in shown[0]


@pytest.mark.parametrize("option", ["--version", "-V"])
def test_version_option(option):
    assert _text(option) == _text("version") == f"hm {__version__}"
