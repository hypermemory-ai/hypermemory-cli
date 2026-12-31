"""HyperMemory on a machine of Claude's cloud, run for real: installed by bash, then fed hook payloads.

There are two ways to install it: the few lines that fetch this package, and a script that carries everything.

Nothing here uses the network or the machine's own ~/.claude: every test has its own HOME.
"""

import json
import os
import subprocess
import sys
from importlib import resources
from pathlib import Path

import pytest

from hypermemory_cli.setup import cloud as cloud_setup

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the script runs on Linux machines in Claude's cloud")

HOOKS = resources.files("hypermemory_cli") / "data" / "hypermemory_cloud.py"
# A `uv` that puts this package's own file where `uv pip install --target` would, and logs how it was called.
UV = """#!/bin/sh
echo "$*" >> "$HOME/uv.log"
while [ "$1" != --target ]; do shift; done
mkdir -p "$2/hypermemory_cli/data" && cp "$HOOKS" "$2/hypermemory_cli/data/"
"""
NOTE = "HyperMemory could not be installed on this machine"
LINK = "https://claude.ai/customize/connectors"
RECALL = "mcp__claude_ai_Any_Name__hm_recall"
STORE = "mcp__HyperMemory__hm_store"
SEND = "mcp__claude-code-remote__send_message"


class Cloud:
    """One cloud machine with one session, driven the way Claude Code calls its hooks."""

    def __init__(self, home: Path):
        self.home = home
        self.bin = home / "bin"
        self.bin.mkdir(exist_ok=True)
        self.env = {"HOME": str(home), "PATH": f"{self.bin}:{os.environ['PATH']}", "HOOKS": str(HOOKS)}
        self.command("uv", UV)

    def command(self, name: str, text: str) -> None:
        """A program of this machine, found before the real one."""
        (self.bin / name).write_text(text)
        (self.bin / name).chmod(0o755)

    def setup(self, text: str | None = None) -> subprocess.CompletedProcess:
        """Run a setup script; the few lines unless another one is given. -e, as somebody's own script may set it."""
        return subprocess.run(
            ["/bin/bash", "-e", "-c", (text or cloud_setup.setup_lines()) + "echo the rest of the script"],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def text(self, name: str) -> str:
        return (self.home / ".claude" / name).read_text()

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


@pytest.fixture(params=["lines", "script"])
def cloud(tmp_path, request) -> Cloud:
    machine = Cloud(tmp_path)
    assert machine.setup(cloud_setup.script() if request.param == "script" else None).returncode == 0
    return machine


# -- installing ---------------------------------------------------------------


def test_what_a_person_approves_is_short_and_plain():
    lines = cloud_setup.setup_lines()
    assert len(lines.splitlines()) <= 7 and len(lines) < 1000
    assert lines.isascii() and "```" not in lines
    assert max(len(line.encode()) for line in lines.splitlines()) <= 120


@pytest.mark.parametrize("make", [cloud_setup.setup_lines, cloud_setup.script])
def test_claude_accepts_it_as_a_setup_script(make):
    """Claude's environment tool refuses a longer script or line, and then nobody gets a card to approve."""
    text = make()
    assert len(text.splitlines()) <= cloud_setup.MOST_LINES
    assert max(len(line.encode()) for line in text.splitlines()) <= cloud_setup.MOST_BYTES_A_LINE
    assert text.isascii()


def test_only_this_package_is_fetched_and_only_as_a_wheel(tmp_path):
    machine = Cloud(tmp_path)
    machine.setup()
    (call,) = (tmp_path / "uv.log").read_text().splitlines()
    assert call.startswith("pip install -qU --no-deps --only-binary :all: --target ")
    assert call.endswith(f" {cloud_setup.PACKAGE}")


def test_installing_twice_keeps_what_was_there(tmp_path):
    claude = tmp_path / ".claude"
    claude.mkdir()
    mine = {"hooks": [{"type": "command", "command": "mine"}]}
    (claude / "settings.json").write_text(json.dumps({"model": "x", "hooks": {"Stop": [mine]}}))
    (claude / "CLAUDE.md").write_text("My rules")
    machine = Cloud(tmp_path)
    machine.setup()

    def installed() -> list[str]:
        """The three files. `hm cloud setup --print` leaves the comments of the hooks file out."""
        code = [line for line in machine.text("hypermemory-cloud.py").splitlines() if not line.startswith("#")]
        return [machine.text("settings.json"), machine.text("CLAUDE.md"), "\n".join(code)]

    first = installed()
    # Either way of installing it replaces the other, in any order.
    for text in (None, cloud_setup.script().replace("; exit 0", ""), None):
        assert "the rest of the script" in machine.setup(text).stdout
        assert installed() == first
    settings = json.loads(first[0])
    assert settings["model"] == "x"
    assert settings["hooks"]["Stop"][0] == mine
    assert len(settings["hooks"]["Stop"]) == 2
    assert first[1].startswith("My rules\n")
    assert first[1].count("mandatory, every turn") == 1
    # Nothing half-written is left.
    assert {path.name for path in claude.iterdir()} == {"settings.json", "CLAUDE.md", "hypermemory-cloud.py"}


def _no_uv(machine: Cloud) -> None:
    machine.command("uv", "#!/bin/sh\nexit 127\n")
    machine.command("python3", f'#!/bin/sh\n[ "$1" = -m ] && exit 1\nexec {sys.executable} "$@"\n')


def _older_package(machine: Cloud) -> None:
    machine.command("uv", UV.replace("&& cp", "&& : cp"))


def _broken_settings(machine: Cloud) -> None:
    (machine.home / ".claude").mkdir()
    (machine.home / ".claude/settings.json").write_text("{broken")


def _no_python(machine: Cloud) -> None:
    for name in ("mkdir", "cat", "grep", "mktemp", "bash", "cp"):
        source = next(place for place in (f"/bin/{name}", f"/usr/bin/{name}") if os.path.exists(place))
        os.symlink(source, machine.bin / name)
    machine.env["PATH"] = str(machine.bin)


@pytest.mark.parametrize("breaks", [_no_uv, _older_package, _broken_settings, _no_python])
def test_a_failure_is_told_and_goes_away_once_it_works(tmp_path, breaks):
    machine = Cloud(tmp_path)
    path = machine.env["PATH"]
    breaks(machine)
    settings = tmp_path / ".claude/settings.json"
    before = settings.read_text() if settings.exists() else None
    for _ in range(2):  # the note is there once, however often it fails
        done = machine.setup()
        assert done.returncode == 0 and "the rest of the script" in done.stdout
        assert machine.text("CLAUDE.md").count(NOTE) == 1
    assert (settings.read_text() if settings.exists() else None) == before
    # Claude is told to run the command in the note, and that is the whole command.
    machine.env["PATH"] = path
    (machine.bin / "python3").unlink(missing_ok=True)
    machine.command("uv", UV)
    settings.unlink(missing_ok=True)
    command = machine.text("CLAUDE.md").split("with this command:\n")[1].split("<!--")[0]
    subprocess.run(["/bin/bash", "-c", command], env=machine.env, check=True, capture_output=True, timeout=60)
    assert NOTE not in machine.text("CLAUDE.md") and "mandatory, every turn" in machine.text("CLAUDE.md")
    assert json.loads(settings.read_text())["hooks"]["Stop"]


def test_a_failure_leaves_a_working_installation_alone(cloud):
    before = [cloud.text(name) for name in ("settings.json", "CLAUDE.md")]
    cloud.command("uv", "#!/bin/sh\nexit 1\n")
    cloud.command("python3", "#!/bin/sh\nexit 1\n")
    assert cloud.setup().returncode == 0
    assert [cloud.text(name) for name in ("settings.json", "CLAUDE.md")] == before


def test_pip_does_it_when_there_is_no_uv(tmp_path):
    machine = Cloud(tmp_path)
    machine.command("uv", "#!/bin/sh\nexit 127\n")
    pip = UV.removeprefix("#!/bin/sh\n")
    machine.command("python3", f'#!/bin/sh\nif [ "$1" != -m ]; then exec {sys.executable} "$@"; fi\n{pip}')
    machine.setup()
    assert "-m pip install" in (tmp_path / "uv.log").read_text()
    assert "mandatory, every turn" in machine.text("CLAUDE.md")


def test_the_rules_look_the_organization_up_before_asking(cloud):
    rules = (cloud.home / ".claude/CLAUDE.md").read_text()
    line = next(text for text in rules.splitlines() if "selection_required" in text)
    assert line.index("If a memory names one") < line.index("ask the person once")
    assert "save the answer under this project's name" in line


def test_the_script_that_carries_everything_lets_the_session_start_as_well(tmp_path):
    machine = Cloud(tmp_path)
    _broken_settings(machine)
    done = machine.setup(cloud_setup.script())
    assert done.returncode == 0 and "was not set up" in done.stdout
    assert machine.text("settings.json") == "{broken"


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
