"""What a prompt really is: a person's words, a note of the app, or a wrapper without the person's words.

The prompt hook and the Stop hook both decide with `read`, so they can never disagree about a turn.

Claude delivers more than typed text as a prompt. It can put `<system-reminder>` blocks in front of it, and in a
Claude project a message arrives wrapped, with who wrote each part in the tags' attributes. The first prompt of a
new project thread can even hold only a notice, while the message itself reaches Claude another way.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from typing import Any

PERSON = "person"  # somebody's words: a turn, and what to search memory for
NOTICE = "notice"  # the app on its own: no turn
UNWORDED = "unworded"  # a turn, but its prompt does not hold the person's words


@dataclass(frozen=True)
class Message:
    kind: str
    words: str = ""  # what the person wrote; only for PERSON


# Finished background tasks, status notes, events of other sessions and of pull requests, and
# interruption markers. A reminder is among them only when it is never closed: closed ones are taken off first.
_NOTICE_PREFIXES = (
    "<task-notification>",
    "<system-reminder",
    "<side-sessions-event>",
    "<ci-monitor-event>",
    "[Request interrupted by user",
    "[SYSTEM NOTIFICATION",
)

# A reminder's closing tag can repeat the attributes of its opening tag, so that text inside cannot close it.
_REMINDER = re.compile(r"\s*<system-reminder(?P<attributes>(?:\s[^>]*)?)>.*?</system-reminder(?P=attributes)>", re.S)

# The report an agent of this conversation hands back when it ends (Claude Code's SubagentHandback),
# such as the memory writer's. The app delivers it like a message from another session, but it is
# the agent's result, as a task notification is: answering it with another writer would never end.
# The transcript has the "Another Claude session" line in front of it, a queued one starts at its tag. When
# the agent read an artifact, the app puts a marker and an indented notice about it before the report.
_HANDBACK = re.compile(
    r"\s*(?:<system-reminder[^>]*>\s*)?(?:Another Claude session sent a message(?: while you were working)?:\s*)?"
    r'<agent-message from="[^"]*">\s*'
    r"(?:<artifact-content-authored-by-others/>[^\n]*\n(?:[ \t][^\n]*\n)*)?"
    r"\[Subagent hand-back\]"
)

# How a message of a Claude project starts.
_WRAPPER = re.compile(
    r"<(?:wake|relay|coordinator-relay|system-note|project_claude_message)\b"
    r"|<(?:project|thread)\b(?=.*<(?:wake|system-note)\b)"
    r"|A message from this project.s coordinator session\b(?=.*<coordinator-relay>)",
    re.S,
)
# Inside it, the message that started the turn and earlier messages that are quoted.
_SPOKEN = re.compile(
    r'<message\b(?=[^>]*\strigger="true")(?=[^>]*\strust="principal")[^>]*>(?P<message>.*?)</message>'
    r'|<cited\b(?=[^>]*\sauthor="user")[^>]*>(?P<cited>.*?)</cited>',
    re.S,
)


def without_reminders(text: str) -> str:
    """The text after the `<system-reminder>` blocks in front of it."""
    while match := _REMINDER.match(text):
        text = text[match.end() :]
    return text.strip()


def is_wrapped(text: str) -> bool:
    """Whether a Claude project delivered this, rather than somebody typing it."""
    return _WRAPPER.match(without_reminders(text)) is not None


def read(text: Any) -> Message:
    """What this prompt is, and what the person wrote in it."""
    if not isinstance(text, str) or not text.strip():
        return Message(UNWORDED)
    rest = without_reminders(text)
    if rest.startswith(_NOTICE_PREFIXES) or _HANDBACK.match(rest) or (not rest and _HANDBACK.match(text)):
        return Message(NOTICE)
    if _WRAPPER.match(rest):
        spoken = (match["message"] or match["cited"] or "" for match in _SPOKEN.finditer(rest))
        rest = "\n".join(filter(None, (html.unescape(words).strip() for words in spoken)))
    return Message(PERSON, rest) if rest else Message(UNWORDED)
