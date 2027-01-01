"""Agent wiring commands: setup, uninstall, doctor, and the hidden hook runtime."""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer
from rich.markup import escape

from .. import __version__, config, output
from ..setup import AGENTS, HOOK_AGENTS, SCOPES, manifest
from ..setup.agents import REGISTRY, titles
from ..setup.paths import SetupError, hm_config_dir
from ..tasks import LINE
from . import app, err

if TYPE_CHECKING:
    from types import ModuleType

    from ..setup.claude_plugin import Existing
    from ..setup.installer import Report


_TARGETS_HELP = f"One or more of {', '.join(AGENTS)}; or all."


@dataclass
class _Outcome:
    agent: str
    status: str  # ok, skipped, failed
    detail: str


class _Details:
    """What only matters when something fails, or to a person who asked for it with --verbose or --dry-run."""

    def __init__(self, *, shown: bool) -> None:
        self._shown = shown
        self._kept: list[str] = []

    def add(self, line: str) -> None:
        if self._shown:
            typer.echo(line)
        else:
            self._kept.append(line)

    def reveal(self) -> None:
        """Show what was kept back, because it explains a failure."""
        for line in self._kept:
            typer.echo(line, err=True)
        self._kept.clear()

    def forget(self) -> None:
        """Drop what was kept back: it went well."""
        self._kept.clear()


_Verbose = Annotated[bool, typer.Option("--verbose", "-v", help="Show every file and setting that changes.")]


def _targets(targets: list[str]) -> tuple[list[str], bool]:
    """The named agents in order without repeats, and whether `all` was asked for."""
    unknown = [name for name in targets if name != "all" and name not in AGENTS]
    if unknown:
        raise typer.BadParameter(
            f"unknown agent {', '.join(map(repr, unknown))}; expected {', '.join(AGENTS)}, or all",
            param_hint="AGENTS...",
        )
    if "all" in targets:
        if set(targets) != {"all"}:
            raise typer.BadParameter("`all` cannot be combined with agent names", param_hint="AGENTS...")
        return list(AGENTS), True
    return list(dict.fromkeys(targets)), False


def _scope(value: str | None) -> str | None:
    if value is not None and value not in SCOPES:
        raise typer.BadParameter(f"expected user or project; got {value!r}")
    return value


def _first_line(text: str) -> str:
    return text.strip().splitlines()[0] if text.strip() else text


def _print_report(report: Report, details: _Details) -> None:
    for line in report.lines:
        details.add(f"  {line}")
    for warning in report.warnings:
        typer.echo(f"  note: {warning}")


def _skip(outcomes: list[_Outcome], agent: str, reason: str, details: _Details) -> None:
    details.add(f"== {agent}: skipped ({reason})")
    outcomes.append(_Outcome(agent, "skipped", reason))


def _fail(outcomes: list[_Outcome], agent: str, reason: str) -> None:
    err.print(f"[red]Error:[/red] {escape(agent)}: {escape(reason)}", highlight=False)
    outcomes.append(_Outcome(agent, "failed", _first_line(reason)))


def _can_ask() -> bool:
    """Whether a person at a terminal can answer."""
    return sys.stdin.isatty()


def _plugin_of(agent: str) -> tuple[ModuleType, str] | None:
    """The module that finds and removes the HyperMemory plugin in this agent, and the name people know it by."""
    from ..setup import claude_plugin, codex_plugin

    return {"claude": (claude_plugin, "Claude"), "codex": (codex_plugin, "Codex")}.get(agent)


def _find_plugin(module: ModuleType, title: str, scope: str, details: _Details) -> list[Existing]:
    """The plugin, connector and leftovers in this agent."""
    findings = module.find(scope, Path.cwd())
    for note in findings.notes:
        details.add(f"  note: {note}")
    if findings.existing:
        details.add(f"  HyperMemory is already in {title}:")
        for item in findings.existing:
            details.add(f"    {item.describe()}")
    return findings.existing


def _find_replaced(agent: str, scope: str, details: _Details) -> list[Existing]:
    """What the CLI takes the place of in this agent: with both, every message is recalled and saved twice."""
    found = _plugin_of(agent)
    if found is None:
        return []
    # A plugin's saved data does no harm and nothing brings it back, so nobody loses it without being asked.
    return [item for item in _find_plugin(*found, scope, details) if item.kind != "data"]


def _remove_one(module: ModuleType, item: Existing, details: _Details) -> str | None:
    """Remove one thing and say so; the problem when it stays."""
    try:
        lines = module.remove(item)
    except (SetupError, OSError) as exc:
        return f"{item.describe()}: {exc}"
    for line in lines:
        details.add(f"  {line}")
    return None


def _remove_from(agent: str, existing: list[Existing], details: _Details) -> list[str]:
    """Remove everything; one that stays does not keep the others. The problems with those that stay."""
    found = _plugin_of(agent)
    if found is None:
        return []
    return [problem for item in existing if (problem := _remove_one(found[0], item, details)) is not None]


def _say_replaced(agent: str, existing: list[Existing]) -> None:
    """The one line about it that everyone sees. Each project file that changed is named: others may share it."""
    from ..setup.claude_plugin import named

    if {item.kind for item in existing} <= {"instructions", "helper"}:
        typer.echo(f"Removed {named(existing)} in {REGISTRY[agent].title}: hm does its job now.")
        return
    projects = sorted({str(item.folder) for item in existing if item.scope == "project" and item.folder})
    if any(item.scope == "desktop" for item in existing):
        projects.insert(0, "the Claude desktop app")
    where = f" (also in {', '.join(projects)})" if projects else ""
    typer.echo(
        f"Replaced {named(existing)} in {REGISTRY[agent].title}{where}, so nothing is saved twice. "
        f"To undo: run `hm uninstall {agent}`, then add it again there."
    )


def _setup_one(name: str, scope: str, *, hooks: bool, dry_run: bool, details: _Details) -> _Outcome:
    """Set up one agent. The plugin goes only after the CLI that replaces it is installed."""
    from ..setup.claude_plugin import named
    from ..setup.installer import install

    replaced = _find_replaced(name, scope, details)
    _print_report(install(name, scope, cwd=Path.cwd(), hooks=hooks, dry_run=dry_run), details)
    if replaced and dry_run:
        details.add(f"  would remove {named(replaced)}, because the CLI does its job")
    elif replaced:
        problems = _remove_from(name, replaced, details)
        if problems:
            raise SetupError(
                "the CLI is installed, but this is still there, so messages may be recalled and saved twice: "
                + "; ".join(problems)
            )
        _say_replaced(name, replaced)
    return _Outcome(name, "ok", f"{scope} scope{', dry run' if dry_run else ''}")


def _summary(outcomes: list[_Outcome], details: _Details) -> None:
    if len(outcomes) < 2:
        return
    width = max(len(o.agent) for o in outcomes)
    details.add("")
    details.add("Summary")
    for outcome in outcomes:
        details.add(f"  {outcome.agent.ljust(width)}  {outcome.status.ljust(7)}  {outcome.detail}")


@app.command(
    epilog="""[bold]Targets[/bold]
  One or more agents (hm setup claude hermes kimi), or all.
  all sets up every supported agent detected on this machine, found by
  its command on PATH or its home directory, and prints a skip line for
  the rest:
    claude    `claude`, $CLAUDE_CONFIG_DIR or ~/.claude
    codex     `codex`, $CODEX_HOME or ~/.codex
    hermes    `hermes`, $HERMES_HOME or ~/.hermes
    kimi      `kimi`, $KIMI_CODE_HOME or ~/.kimi-code
    openclaw  `openclaw`, $OPENCLAW_STATE_DIR or ~/.openclaw
  An agent that cannot take the options (hermes: user scope only, no
  --no-hooks) gets its own message and the others still run; under all
  it is skipped, when named it fails. One failing agent does not stop the
  rest. Exit code 1 if any agent failed; several agents end with a
  summary table.

[bold]Installs[/bold] (user scope; project scope writes the same files into the repo)
  claude: hooks in ~/.claude/settings.json run ~/.claude/hooks/hypermemory/hm-hook.sh
  claude: skill ~/.claude/skills/hypermemory-cli/SKILL.md, agent ~/.claude/agents/hypermemory-memory-writer.md
  claude: a marked block in ~/.claude/CLAUDE.md
  claude: the hm memory commands in permissions.allow of ~/.claude/settings.json, so saving never waits for a prompt
  claude: HyperMemory's connector on your Claude account is blocked on this computer, in deniedMcpServers of
  ~/.claude/settings.json and by a hook; Claude's cloud sessions keep it
  codex: hooks in $CODEX_HOME/hooks.json run $CODEX_HOME/hooks/hypermemory/hm-hook.sh
  codex: skill $CODEX_HOME/skills/hypermemory-cli/SKILL.md, a marked block in $CODEX_HOME/AGENTS.md
  codex: the hm memory commands in $CODEX_HOME/rules/hypermemory.rules, so searching and saving never wait for a prompt
  hermes: memory provider plugin $HERMES_HOME/plugins/hypermemory/, skill $HERMES_HOME/skills/hypermemory-cli/SKILL.md,
  and memory.provider set to hypermemory (user scope only)
  kimi: hook tables in $KIMI_CODE_HOME/config.toml run $KIMI_CODE_HOME/hooks/hypermemory/hm-hook.sh
  kimi: skill $KIMI_CODE_HOME/skills/hypermemory-cli/SKILL.md, a marked block in $KIMI_CODE_HOME/AGENTS.md
  kimi --scope project: skill and block under .kimi-code/ in the repo; hooks stay in config.toml
  openclaw: plugin ~/.config/hypermemory/openclaw/hypermemory-cli enabled in ~/.openclaw/openclaw.json,
  skill ~/.openclaw/skills/hypermemory-cli/SKILL.md, a marked block in the workspace AGENTS.md
  Every write is recorded in ~/.config/hypermemory/setup-manifest.json; `hm uninstall` removes exactly those.

[bold]Replaces[/bold]
  claude, codex: use either the HyperMemory plugin or MCP connector, or this CLI. When one is already
  there, setup installs the CLI, removes the other and says so in one line, with how to undo it.
  That includes a connector in the Claude desktop app's own settings.

  Other hooks are never touched.

[bold]Examples[/bold]
  hm setup claude
  hm setup claude hermes kimi
  hm setup all --dry-run    # list every change, and make none
  hm setup codex --scope project
  hm setup all --scope project""",
)
def setup(
    targets: Annotated[list[str], typer.Argument(help=_TARGETS_HELP, metavar="AGENTS...", show_default=False)],
    scope: Annotated[str, typer.Option("--scope", help="user (global) or project (current git repo).")] = "user",
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Print planned changes; write nothing.")] = False,
    no_hooks: Annotated[bool, typer.Option("--no-hooks", help="Skip the hook shim and hook entries.")] = False,
    verbose: _Verbose = False,
) -> None:
    """Set up HyperMemory in your agents: Claude Code, Codex, Hermes, Kimi Code, OpenClaw."""
    _scope(scope)
    names, every = _targets(targets)
    outcomes: list[_Outcome] = []
    details = _Details(shown=verbose or dry_run)
    for name in names:
        spec = REGISTRY[name]
        found = spec.detect() if every else None
        if every and found is None:
            _skip(outcomes, name, spec.not_detected(), details)
            continue
        problem = spec.unsupported(scope, hooks=not no_hooks)
        if problem is not None:
            if every:
                _skip(outcomes, name, problem, details)
            else:
                _fail(outcomes, name, problem)
            continue
        details.forget()
        details.add(f"== {name} ({scope} scope){' [dry run]' if dry_run else ''}")
        if found is not None:
            details.add(f"  detected: {found}")
        try:
            outcomes.append(_setup_one(name, scope, hooks=not no_hooks, dry_run=dry_run, details=details))
        except (SetupError, OSError) as exc:
            details.reveal()
            _fail(outcomes, name, str(exc))
    details.forget()
    _summary(outcomes, details)
    _finish(outcomes, dry_run=dry_run)


@app.command(name="next-steps", hidden=True)
def next_steps_command() -> None:
    """End an install: what only the person can do, and that HyperMemory works (used by install.sh)."""
    from ..setup import next_steps

    try:
        result = next_steps.finish(checked=True)
    except (SetupError, OSError) as exc:
        err.print(f"[red]Error:[/red] {escape(str(exc))}", highlight=False)
        raise typer.Exit(1) from None
    if result is not None:
        typer.echo(result)


def _finish(outcomes: list[_Outcome], *, dry_run: bool) -> None:
    """The exit code, and how to go on."""
    from ..setup import next_steps

    done = [outcome.agent for outcome in outcomes if outcome.status == "ok"]
    # The installer ends with this itself, after its own check.
    if done and not dry_run and not os.environ.get("HYPERMEMORY_INSTALLER"):
        result = next_steps.finish(checked=False)
        if result is not None:
            typer.echo(result)
    if any(outcome.status == "failed" for outcome in outcomes):
        raise typer.Exit(1)
    if not done:
        err.print("No supported agent was detected; install one, or name it: hm setup <agent>.")
        raise typer.Exit(1)


@app.command(
    epilog="""[bold]Updates[/bold]
  The hm command, and HyperMemory in every agent you set up with it. It
  does the same as running the installer again, but never adds HyperMemory
  to an agent that does not have it: hm setup <agent> does that.

  Agents set up for one project only (--scope project) keep their files.
  Run hm setup <agent> --scope project in that project to refresh them.

[bold]Examples[/bold]
  hm install --update""",
)
def install(
    update: Annotated[bool, typer.Option("--update", help="Update hm and the agents it is set up in.")] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Show everything the installer does.")] = False,
) -> None:
    """Get the latest version: hm install --update."""
    from ..setup import update as updater

    if not update:
        raise typer.BadParameter(
            "hm is already installed. To update it, run `hm install --update`; to add an agent, `hm setup <agent>`",
            param_hint="--update",
        )
    try:
        if os.name == "nt":
            typer.echo("Checking for HyperMemory updates...")
            latest = updater.pypi_latest_version()
            if latest == __version__:
                typer.echo(f"HyperMemory CLI {__version__} is already up to date on PyPI.")
            log = updater.run_windows(updater.arguments())
            if sys.stdin.isatty() and sys.stdout.isatty():
                typer.echo(f"Update starting in a separate window. The result is also saved to {log}.")
            else:
                typer.echo(f"Update started in the background. Check {log} for progress and the result.")
            return
        args = updater.arguments()
        script = updater.fetch()
        updater.run(script, ["--verbose", *args] if verbose else args)
    except (SetupError, OSError) as exc:
        err.print(f"[red]Error:[/red] {escape(str(exc))}", highlight=False)
        raise typer.Exit(1) from None


def _recorded_agents(scope: str | None) -> list[str]:
    """Every agent the manifest records an install for (in this scope), in registry order, unknown ones last."""
    data = manifest.load()
    recorded = {
        str(entry.get("agent")) for entry in data["installs"].values() if scope is None or entry.get("scope") == scope
    }
    return [name for name in AGENTS if name in recorded] + sorted(recorded - set(AGENTS))


def _uninstall_agents(names: list[str], scope: str | None, details: _Details, *, dry_run: bool) -> list[_Outcome]:
    """Take HyperMemory out of each agent; one failing agent does not stop the rest."""
    from ..setup.installer import uninstall as run_uninstall

    outcomes: list[_Outcome] = []
    for name in names:
        details.forget()
        details.add(f"== {name}{' [dry run]' if dry_run else ''}")
        if name not in REGISTRY:
            _fail(outcomes, name, f"the manifest records {name!r}, an agent this hm does not know; upgrade hm")
            continue
        try:
            report = run_uninstall(name, scope=scope, cwd=Path.cwd(), dry_run=dry_run)
        except (SetupError, OSError) as exc:
            details.reveal()
            _fail(outcomes, name, str(exc))
            continue
        _print_report(report, details)
        nothing = any(line.startswith("nothing recorded") for line in report.lines)
        outcomes.append(_Outcome(name, "ok", "nothing recorded" if nothing else "dry run" if dry_run else "removed"))
    details.forget()
    _summary(outcomes, details)
    gone = [outcome.agent for outcome in outcomes if outcome.detail == "removed"]
    clean = [outcome.agent for outcome in outcomes if outcome.detail == "nothing recorded"]
    if gone:
        typer.echo(f"Removed from {titles(gone)}.")
    if clean:
        typer.echo(f"Nothing to remove from {titles(clean)}: `hm setup` did not set it up.")
    return outcomes


def _plugins_present(details: _Details, *, dry_run: bool) -> dict[str, list[Existing]]:
    """The HyperMemory plugins and connectors in Claude and Codex, which `hm setup` did not install."""
    present: dict[str, list[Existing]] = {}
    for agent in ("claude", "codex"):
        found = _plugin_of(agent)
        if found is None or not REGISTRY[agent].home().is_dir():
            continue
        module, title = found
        details.add(f"== HyperMemory plugin in {title}{' [dry run]' if dry_run else ''}")
        try:
            existing = _find_plugin(module, title, "user", details)
        except (SetupError, OSError) as exc:
            typer.echo(f"  note: could not check {title} for the HyperMemory plugin: {exc}")
            continue
        if existing:
            present[agent] = existing
        else:
            details.add("  none")
    return present


def _uninstall_plugins(details: _Details, *, dry_run: bool, yes: bool) -> None:
    """Remove those too, because uninstalling means HyperMemory is gone.

    One question for all of them, and none with --yes. With nobody to ask, they stay and are named. hm stays when
    one that should go could not be removed.
    """
    from ..setup.claude_plugin import named
    from ..setup.codex_plugin import CHATGPT_NOTE

    present = _plugins_present(details, dry_run=dry_run)
    if not present:
        return
    what = " and ".join(f"{named(existing)} from {REGISTRY[agent].title}" for agent, existing in present.items())
    if dry_run:
        details.add(f"  would {'remove' if yes else 'ask whether to remove'} {what} too")
        return
    if not yes and not _can_ask():
        typer.echo(f"Not removed: {what}. Nobody is here to say so; `hm uninstall --yes` removes it too.")
        return
    if not yes:
        typer.echo(f"\n{LINE}")  # sets the question apart from what was done
        if not typer.confirm(f"Remove {what} too?", default=True):
            return
    problems = [problem for agent, existing in present.items() for problem in _remove_from(agent, existing, details)]
    if problems:
        err.print("[red]Error:[/red] could not be removed: " + escape("; ".join(problems)), highlight=False)
        err.print("hm is still installed. Fix this and run `hm uninstall` again.")
        raise typer.Exit(1)
    typer.echo(f"Removed {what}.")
    if "codex" in present:
        typer.echo(CHATGPT_NOTE)


def _remove_hm(details: _Details, *, dry_run: bool) -> bool:
    """Remove what hm keeps for itself (sign-in, settings, caches), then the hm program, last of all.

    False when another copy could not be removed. Once the program is gone only plain output works:
    its libraries load parts of themselves when they are first needed, and those are gone too.
    """
    from ..setup import cloud, program, terminal, weekly_job

    details.add(f"== hm{' [dry run]' if dry_run else ''}")
    removal = program.how_to_remove(program.running())
    if dry_run:
        details.add("  would remove your sign-in and settings from this computer")
        details.add(f"  would run: {removal}")
        return True
    if not config.forget():
        raise SetupError("your sign-in could not be removed from the system keyring; unlock it and run this again")
    for name in ("hook-state", "skill-cache"):
        shutil.rmtree(hm_config_dir() / name, ignore_errors=True)
    note = weekly_job.forget()
    if note is not None:
        typer.echo(note)
    details.add("  removed your sign-in and settings from this computer")
    # The note about it stays as well: it is still true, and an install after this one has nothing to do there.
    if cloud.status() in (cloud.DONE, cloud.OPENED):
        typer.echo(
            f"Claude's cloud sessions keep HyperMemory. To end that, disconnect it at {cloud.CONNECTORS_PAGE} and "
            f"delete its lines from your environment's setup script at {cloud.SESSION_PAGE}."
        )
    if os.name == "nt":
        from ..setup import windows_lifecycle

        log = windows_lifecycle.start([removal.command], env=removal.env)
        typer.echo(f"  program removal started; check {log} for the result")
        return True
    search = os.pathsep.join(filter(None, [os.environ.get("PATH"), terminal.search_path()]))
    removed, kept = program.remove_others(search)
    for what in removed:
        details.add(f"  removed another copy: {what}")
    for path in terminal.restore():
        details.add(f"  removed the HyperMemory lines from {path}")
    for problem in kept:
        typer.echo(f"Error: another copy of hm could not be removed: {problem}", err=True)
    program.remove(removal)
    details.add("  removed the hm command")
    return not kept


@app.command(
    epilog="""[bold]Removes[/bold]
  hm uninstall removes everything in one go: HyperMemory from every agent
  that `hm setup` set up, your sign-in and settings on this computer, and
  the hm command itself, with the tool that installed it (uv, pipx or
  pip). hm uninstall all does the same.

  When the HyperMemory plugin or MCP connector is in Claude or Codex as
  well, it asks once whether to remove that too. --yes removes it without
  asking.

  Your memories stay in your HyperMemory account. Two small files stay in
  ~/.config/hypermemory: projects.json records the organization of each
  project, and the HyperMemory plugins use it as well; cloud-setup.json
  records that Claude's cloud sessions are set up, which they still are.

[bold]Removes less[/bold]
  Name agents to take HyperMemory out of those only, and keep hm.
  --scope does that for every agent set up in that scope.
  --keep-hm does it for every agent and keeps hm and your sign-in.

  Only what the setup manifest (~/.config/hypermemory/setup-manifest.json)
  records is removed from an agent. If an agent fails, the others are
  still done, hm stays so you can run this again, and the exit code is 1.

[bold]Examples[/bold]
  hm uninstall
  hm uninstall --yes
  hm uninstall --dry-run
  hm uninstall claude
  hm uninstall codex --scope project
  hm uninstall --keep-hm""",
)
def uninstall(
    targets: Annotated[
        list[str] | None,
        typer.Argument(
            help=f"Only these agents: {', '.join(AGENTS)}. Without a name, everything, hm included.",
            metavar="[AGENTS...]",
            show_default=False,
        ),
    ] = None,
    scope: Annotated[
        str | None, typer.Option("--scope", help="Only agents set up in this scope, user or project; keeps hm.")
    ] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Print what would be removed.")] = False,
    keep_hm: Annotated[bool, typer.Option("--keep-hm", help="Keep the hm command and your sign-in.")] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Remove everything without asking.")] = False,
    verbose: _Verbose = False,
) -> None:
    """Remove HyperMemory from this computer: every agent, your sign-in and hm itself."""
    _scope(scope)
    names, every = _targets(targets or ["all"])
    if every:
        try:
            names = _recorded_agents(scope)
        except SetupError as exc:
            err.print(f"[red]Error:[/red] {escape(str(exc))}", highlight=False)
            raise typer.Exit(1) from None
    with_hm = every and scope is None and not keep_hm
    if not names:
        where = f" ({scope} scope)" if scope else ""
        typer.echo(f"No agent is recorded in {manifest.manifest_path()}{where}.")
    details = _Details(shown=verbose or dry_run)
    outcomes = _uninstall_agents(names, scope, details, dry_run=dry_run)
    if any(o.status == "failed" for o in outcomes):
        if with_hm:
            err.print("hm is still installed, because it is needed to finish this. Run `hm uninstall` again.")
        raise typer.Exit(1)
    if not with_hm:
        return
    _uninstall_plugins(details, dry_run=dry_run, yes=yes)
    try:
        complete = _remove_hm(details, dry_run=dry_run)
    except (SetupError, OSError) as exc:
        err.print(f"[red]Error:[/red] hm is not completely removed: {escape(str(exc))}", highlight=False)
        raise typer.Exit(1) from None
    if dry_run:
        return
    if not complete:
        typer.echo("HyperMemory is uninstalled, except for the other copy of hm named above.", err=True)
        raise typer.Exit(1)
    typer.echo("HyperMemory is uninstalled. Your memories stay in your account.")


@app.command(name="terminal", hidden=True)
def terminal_command(
    directory: Annotated[Path, typer.Argument(help="The folder the installed hm command is in.")],
) -> None:
    """Make new terminals find this hm: removes older copies, adds its folder to PATH (used by install.sh)."""
    from ..setup import terminal

    try:
        lines = terminal.ensure(directory)
    except (SetupError, OSError) as exc:
        err.print(f"[red]Error:[/red] {escape(str(exc))}", highlight=False)
        raise typer.Exit(1) from None
    for line in lines:
        typer.echo(line)


_MARK = {"pass": "PASS", "warn": "WARN", "fail": "FAIL", "skip": "SKIP"}


@app.command(
    epilog="""[bold]Examples[/bold]
  hm doctor
  hm doctor --json""",
)
def doctor() -> None:
    """Check that everything works: your sign-in, the server and every agent.

    Exits non-zero when any check fails; the global --json flag prints the checks as one JSON object.
    """
    from ..setup import doctor as doctor_module

    try:
        checks = doctor_module.run(Path.cwd())
    except SetupError as exc:
        err.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(1) from None
    if output.json_mode():
        typer.echo(doctor_module.as_json(checks))
    else:
        for check in checks:
            typer.echo(f"{_MARK[check.status]}  {check.name}: {check.detail}")
    if any(check.status == "fail" for check in checks):
        raise typer.Exit(1)


@app.command(hidden=True)
def hook(
    event: Annotated[str, typer.Argument(help="session-start, user-prompt-submit, stop, subagent-stop, or pre-tool-use.")],
    agent: Annotated[str, typer.Option("--agent", help="claude, codex or kimi.")],
) -> None:
    """Agent lifecycle hook runtime (called by the hm-hook.sh shim; reads the payload on stdin)."""
    spec = REGISTRY.get(agent)
    runtime = spec.hook_runtime() if spec is not None else None
    if runtime is None:
        raise typer.BadParameter(f"expected {' or '.join(HOOK_AGENTS)}; got {agent!r}")
    hooks = runtime
    if event not in hooks.EVENT_NAMES:
        raise typer.BadParameter(f"expected one of {', '.join(hooks.EVENT_NAMES)}; got {event!r}")
    try:
        result = hooks.run(event, agent, sys.stdin.read())
    except Exception as exc:  # fail open: a hook bug must never block the agent
        print(f"HyperMemory hook {event} failed open: {type(exc).__name__}: {exc}", file=sys.stderr)
        if agent == "codex":
            print("{}")
        return
    if result.output is not None:
        print(result.stdout())
    if result.notes:
        print("; ".join(result.notes), file=sys.stderr)
