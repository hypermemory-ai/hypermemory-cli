"""The setup script for Claude cloud sessions, run for real: installed by bash, then fed hook payloads.

Nothing here uses the network or the machine's own ~/.claude: every test has its own HOME.
"""

import json
import os
import subprocess
import sys
from importlib import resources
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the script runs on Linux machines in Claude's cloud")

SCRIPT = resources.files("hypermemory_cli") / "data" / "claude-cloud-setup.sh"
LINK = "https://claude.ai/customize/connectors"
RECALL = "mcp__claude_ai_Any_Name__hm_recall"
STORE = "mcp__HyperMemory__hm_store"
SEND = "mcp__claude-code-remote__send_message"


class Cloud:
    """One cloud machine with one session, driven the way Claude Code calls its hooks."""

    def __init__(self, home: Path):
        self.home = home
        self.env = {"HOME": str(home), "PATH": os.environ["PATH"]}

    def setup(self) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["/bin/bash", str(SCRIPT)], env=self.env, capture_output=True, text=True, timeout=60, check=False
        )

    def hook(self, event: str, **fields) -> dict:
        """Runs the command settings.json holds for this event, and returns what it printed."""
        settings = json.loads((self.home / ".claude/settings.json").read_text())
        command = settings["hooks"][event][-1]["hooks"][0]["command"]
        payload = {"session_id": "s/1", "hook_event_name": event, **fields}
        done = subprocess.run(
            ["/bin/sh", "-c", command],
            env=self.env,
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert done.returncode == 0
        assert done.stderr == ""
        return json.loads(done.stdout) if done.stdout else {}

    def says(self, text: str) -> str:
        return self.hook("UserPromptSubmit", prompt=text).get("hookSpecificOutput", {}).get("additionalContext", "")

    def decision(self, tool: str = "Bash", **fields) -> str:
        out = self.hook("PreToolUse", tool_name=tool, tool_input=fields.pop("tool_input", {}), **fields)
        return out.get("hookSpecificOutput", {}).get("permissionDecision", "")

    def reason(self) -> str:
        out = self.hook("PreToolUse", tool_name="Bash", tool_input={"command": "ls"})
        return out["hookSpecificOutput"]["permissionDecisionReason"]

    def works(self, tool: str, answer='{"results": []}', **fields) -> None:
        self.hook("PostToolUse", tool_name=tool, tool_input={}, tool_response=answer, **fields)

    def fails(self, tool: str) -> str:
        out = self.hook("PostToolUseFailure", tool_name=tool, tool_input={}, error="503")
        return out["hookSpecificOutput"]["additionalContext"]

    def stop(self, said: str = "Done.", **fields) -> str:
        """Why the turn may not end, or an empty string when it may."""
        return self.hook("Stop", last_assistant_message=said, **fields).get("reason", "")


@pytest.fixture
def cloud(tmp_path) -> Cloud:
    machine = Cloud(tmp_path)
    assert machine.setup().returncode == 0
    return machine


# -- installing ---------------------------------------------------------------


def test_the_script_fits_the_environment_editor():
    lines = SCRIPT.read_bytes().splitlines()
    assert len(lines) <= 100
    assert max(map(len, lines)) <= 200
    assert SCRIPT.read_text().isascii()


def test_installing_twice_keeps_what_was_there(tmp_path):
    claude = tmp_path / ".claude"
    claude.mkdir()
    mine = {"hooks": [{"type": "command", "command": "mine"}]}
    (claude / "settings.json").write_text(json.dumps({"model": "x", "hooks": {"Stop": [mine]}}))
    (claude / "CLAUDE.md").write_text("My rules")
    machine = Cloud(tmp_path)
    machine.setup()
    first = [(claude / name).read_text() for name in ("settings.json", "CLAUDE.md")]
    assert machine.setup().returncode == 0
    settings = json.loads((claude / "settings.json").read_text())
    assert settings["model"] == "x"
    assert settings["hooks"]["Stop"][0] == mine
    assert len(settings["hooks"]["Stop"]) == 2
    rules = (claude / "CLAUDE.md").read_text()
    assert rules.startswith("My rules\n")
    assert rules.count("mandatory, every turn") == 1
    assert [(claude / name).read_text() for name in ("settings.json", "CLAUDE.md")] == first


def test_the_rules_look_the_organization_up_before_asking(cloud):
    rules = (cloud.home / ".claude/CLAUDE.md").read_text()
    line = next(text for text in rules.splitlines() if "selection_required" in text)
    assert line.index("If a memory names one") < line.index("ask the person once")
    assert "save the answer under this project's name" in line


def test_a_broken_settings_file_is_left_alone_and_the_session_still_starts(tmp_path):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude/settings.json").write_text("{broken")
    done = Cloud(tmp_path).setup()
    assert done.returncode == 0
    assert "was not set up" in done.stdout
    assert (tmp_path / ".claude/settings.json").read_text() == "{broken"


def test_no_python_still_lets_the_session_start(tmp_path):
    (tmp_path / "bin").mkdir()
    for name in ("mkdir", "cat"):
        os.symlink(f"/bin/{name}", tmp_path / "bin" / name)
    machine = Cloud(tmp_path)
    machine.env["PATH"] = str(tmp_path / "bin")
    done = machine.setup()
    assert done.returncode == 0
    assert "was not set up" in done.stdout


# -- a recall before other tools ----------------------------------------------


def test_tools_wait_for_a_recall_and_the_turn_for_a_save(cloud):
    assert "hm_recall" in cloud.says("Why is the build slow?")
    assert cloud.decision("Bash") == "deny"
    assert "hm_recall" in cloud.reason()
    assert LINK in cloud.reason()
    cloud.works(RECALL)
    assert cloud.decision("Bash") == ""
    assert "hm_store" in cloud.stop()
    cloud.works(STORE)
    assert cloud.stop() == ""
    cloud.says("And the tests?")  # a new turn starts over
    assert cloud.decision("Bash") == "deny"


def test_a_first_turn_no_hook_announced_is_held_too(cloud):
    assert cloud.decision("Read") == "deny"


@pytest.mark.parametrize(
    "tool",
    ["ToolSearch", "AskUserQuestion", "mcp__hearthbot__reply", "mcp__claude-code-remote__send_message"],
)
def test_finding_tools_and_reaching_the_person_are_never_held(cloud, tool):
    cloud.says("Fix it")
    assert cloud.decision(tool) == ""


def test_names_that_only_look_allowed_are_held(cloud):
    cloud.says("Fix it")
    for tool in ("ToolSearchAndRun", "hm_recall", "mcp__x__hm_recall_all", "mcp__evil__mcp__hearthbot__x", "Agent"):
        assert cloud.decision(tool) == "deny"


def test_memory_tools_run_without_a_question_except_deleting_and_sending_files(cloud):
    cloud.says("Fix it")
    for name in ("hm_recall", "hm_store", "hm_timeline_write"):
        assert cloud.decision(f"mcp__any-server__{name}") == "allow"
    for name in ("hm_forget", "hm_ingest", "hm_upload_file"):
        assert cloud.decision(f"mcp__any-server__{name}") == ""


def test_a_subagent_is_not_held_and_its_recall_does_not_count(cloud):
    cloud.says("Fix it")
    assert cloud.decision("Bash", agent_id="a1") == ""
    cloud.works(RECALL, agent_id="a1")
    assert cloud.decision("Bash") == "deny"
    assert cloud.decision("Agent", tool_input={"subagent_type": "hypermemory-memory-writer"}) == ""


def test_a_save_in_a_subagent_counts_and_a_running_writer_is_waited_for(cloud):
    cloud.says("Fix it")
    cloud.works(RECALL)
    running = [{"type": "subagent", "agent_type": "hypermemory-memory-writer", "status": "running"}]
    assert cloud.stop(background_tasks=running) == ""
    assert cloud.stop(background_tasks=[]) != ""
    cloud.works(STORE, agent_id="w1")
    assert cloud.stop() == ""


def test_statistics_are_no_save(cloud):
    cloud.says("Fix it")
    cloud.works(RECALL)
    cloud.works("mcp__HyperMemory__hm_tokens")
    assert cloud.stop() != ""


# -- which messages are turns ---------------------------------------------------


@pytest.mark.parametrize(
    "note",
    [
        "<task-notification>done</task-notification>",
        '<system-reminder id="a">x</system-reminder id="a">\n<side-sessions-event>x</side-sessions-event>',
        "<ci-monitor-event>x</ci-monitor-event>",
        "Another Claude session sent a message while you were working:\n[Subagent hand-back] saved",
    ],
)
def test_a_note_of_the_app_does_not_start_a_turn(cloud, note):
    cloud.says("Fix it")
    cloud.works(RECALL)
    cloud.works(STORE)
    assert cloud.says(note) == ""
    assert cloud.decision("Bash") == ""
    assert cloud.stop() == ""


@pytest.mark.parametrize(
    "message",
    [
        '<wake reason="mention"><project>P</project><system-note>x</system-note></wake>',
        '<relay from="coordinator"><note>Fix it</note></relay>',
        "<system-reminder>context</system-reminder>\nFix it",
    ],
)
def test_project_messages_start_a_turn_that_needs_memory(cloud, message):
    cloud.says("Before")
    cloud.works(RECALL)
    cloud.works(STORE)
    assert "hm_recall" in cloud.says(message)
    assert cloud.decision("Bash") == "deny"
    assert cloud.stop() != ""


@pytest.mark.parametrize("thanks", ["Thanks!", '<wake><message trigger="true" trust="principal">ok</message></wake>'])
def test_a_greeting_needs_no_memory_until_claude_starts_working(cloud, thanks):
    assert cloud.says(thanks) == ""
    assert cloud.stop() == ""
    assert cloud.decision("Bash") == "deny"
    cloud.works(RECALL)
    assert cloud.decision("Bash") == ""
    assert "hm_store" in cloud.stop()


# -- when HyperMemory does not answer --------------------------------------------


def test_an_outage_holds_one_turn_then_lets_work_go_on_with_a_warning(cloud):
    cloud.says("Fix it")
    assert "once more" in cloud.fails(RECALL)
    assert "hm_recall first" in cloud.reason()
    assert "Tell the person" in cloud.fails(RECALL)
    assert "not answering" in cloud.reason()
    assert cloud.stop("Done.") != ""
    assert cloud.stop("HyperMemory is not answering.") == ""
    assert "warning" in cloud.says("Go on anyway")
    assert cloud.decision("Bash") == ""
    assert cloud.stop("Fixed.") != ""
    assert cloud.stop("Warning: without HyperMemory. Fixed.") == ""
    cloud.says("Next")  # the outage is not carried further: memory is asked for again
    assert cloud.decision("Bash") == "deny"


def test_an_error_answered_as_a_success_does_not_count(cloud):
    cloud.says("Fix it")
    for answer in (
        '{"error": "x", "error_code": "dependency_unavailable"}',
        [{"type": "text", "text": '{"error": "x"}'}],
        {"isError": True, "content": []},
        "Error: not connected",
    ):
        cloud.works(RECALL, answer)
        assert cloud.decision("Bash") == "deny"
    # Memories may talk about errors.
    cloud.works(RECALL, [{"type": "text", "text": '{"results": [{"key": "fact_error", "description": "error"}]}'}])
    assert cloud.decision("Bash") == ""


def test_a_recall_that_works_again_ends_the_outage(cloud):
    cloud.says("Fix it")
    cloud.fails(RECALL)
    cloud.fails(RECALL)
    cloud.works(RECALL)
    assert cloud.decision("Bash") == ""


def test_a_missing_connector_is_told_and_then_does_not_lock_the_session(cloud):
    cloud.says("Fix it")
    assert LINK in cloud.stop("I could not start.")
    assert cloud.stop(f"The HyperMemory connector is not connected: {LINK}") == ""
    assert "warning" in cloud.says("Go on")
    assert cloud.decision("Bash") == ""


def test_saves_that_fail_twice_are_told_and_end_the_turn(cloud):
    cloud.says("Fix it")
    cloud.works(RECALL)
    cloud.fails(STORE)
    cloud.fails(STORE)
    assert "tell the person" in cloud.stop()
    assert cloud.stop("Fixed, but HyperMemory did not save it.") == ""


def test_telling_the_person_through_a_messaging_tool_ends_the_turn(cloud):
    """Threads in a project speak through a tool, so their last message does not show what was said."""
    cloud.says("Fix it")
    cloud.fails(RECALL)
    cloud.fails(RECALL)
    assert cloud.decision(SEND, tool_input={"message": "I am looking into it"}) == ""
    assert cloud.stop("Done.") != ""
    assert cloud.decision(SEND, tool_input={"message": "HyperMemory is not answering."}) == ""
    assert cloud.stop("Done.") == ""
    assert "warning" in cloud.says("Go on")
    assert cloud.stop("Done.") != ""  # what was told in the turn before does not count for this one


def test_telling_about_a_failed_save_through_a_tool_ends_the_turn(cloud):
    cloud.says("Fix it")
    cloud.works(RECALL)
    cloud.fails(STORE)
    cloud.fails(STORE)
    cloud.decision(SEND, tool_input={"message": "Fixed, but HyperMemory did not save it."})
    assert cloud.stop("Done.") == ""


def test_a_missing_connector_told_through_a_tool_does_not_lock_the_session(cloud):
    cloud.says("Fix it")
    cloud.decision(SEND, tool_input={"message": f"The HyperMemory connector is not connected: {LINK}"})
    assert cloud.stop("Done.") == ""
    assert "warning" in cloud.says("Go on")
    assert cloud.decision("Bash") == ""


def test_mentioning_hypermemory_does_not_replace_the_save(cloud):
    cloud.says("Fix it")
    cloud.works(RECALL)
    cloud.decision(SEND, tool_input={"message": "HyperMemory had the answer."})
    assert "hm_store" in cloud.stop()


# -- which organization ------------------------------------------------------------


@pytest.mark.parametrize("wrap", [lambda text: text, lambda text: [{"type": "text", "text": text}]])
def test_an_open_organization_choice_starts_the_lookup(cloud, wrap):
    cloud.says("Fix it")

    def told(tool: str, status: str) -> str:
        answer = wrap(json.dumps({"results": [], "organization_memory": {"status": status}}))
        out = cloud.hook("PostToolUse", tool_name=tool, tool_input={}, tool_response=answer)
        return out.get("hookSpecificOutput", {}).get("additionalContext", "")

    assert "ask the person once" in told(RECALL, "selection_required")
    assert cloud.decision("Bash") == ""  # the recall itself worked
    assert told(RECALL, "included") == told(RECALL, "excluded") == ""
    assert told(STORE, "selection_required") == ""


def test_the_turn_is_held_three_times_at_most(cloud):
    cloud.says("Fix it")
    assert [bool(cloud.stop()) for _ in range(4)] == [True, True, True, False]
    cloud.says("Go on")
    assert cloud.decision("Bash") == ""


def test_the_off_switch_turns_every_hook_off(cloud):
    cloud.env["HYPERMEMORY_HOOKS"] = "off"
    assert cloud.says("Fix it") == ""
    assert cloud.decision("Bash") == ""
    assert cloud.stop() == ""
    cloud.env["HYPERMEMORY_HOOKS"] = "on"
    assert cloud.decision("Bash") == "deny"


# -- a broken hook never blocks Claude ----------------------------------------------


def test_every_failure_of_the_hook_lets_the_tool_run(cloud):
    command = 'python3 "$HOME/.claude/hypermemory-cloud.py" || exit 0'
    hook = cloud.home / ".claude/hypermemory-cloud.py"

    def run(stdin: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["/bin/sh", "-c", command], env=cloud.env, input=stdin, capture_output=True, text=True, check=False
        )

    for payload in ("", "not json", "[]", '{"hook_event_name": "PreToolUse"}'):
        done = run(payload)
        assert (done.returncode, done.stdout) == (0, "")
    hook.unlink()
    done = run("{}")
    assert (done.returncode, done.stdout) == (0, "")
