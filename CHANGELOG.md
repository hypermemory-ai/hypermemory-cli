# Changelog

## 2.3.19

### Fixed

- Token use of Claude Code: Input now holds everything new the model read, such as your messages, files and command
  results. Claude Code sends nearly all of it through its cache, so it was counted under Cache and Input showed almost
  nothing. Cache is now only what was read again. Hermes and OpenClaw count the same way. Use reported before this
  version keeps its old split; the total is the same.
- Claude's thinking is reported as Reasoning. It was always counted in Output, but Reasoning stayed 0.

## 2.3.18

### Added

- The Weekly Summary, for the accounts it is open for so far. On Fridays at 4 pm Claude writes what your week added up
  to, from your own memories, and HyperMemory sends it to you as an email. `hm setup` asks once whether you want it,
  and Claude then adds the job to the Claude desktop app. `hm weekly-summary on` and `off` change your mind.

## 2.3.17

### Changed

- What only you can do is set apart from what `hm` does: a line, numbered steps and a question you answer with y or n.
  On a no, `hm` says why it is needed and waits until you press Return. This is how you approve the hooks in Codex,
  trust a project in Claude, and finish `hm cloud setup`. For Codex and Claude, `hm` also looks whether it was done.
  Signing in looks the same, and continues by itself.
- An install leaves as little as possible to do by hand. It no longer opens the page for Claude's cloud sessions or says that
  they lack HyperMemory: only you can change your cloud environment. `hm cloud setup` still does it when you want
  it.
- Nothing tells you to remove the HyperMemory plugin or connector from your Claude account any more. Claude lets no
  program remove either there, so `hm` switches them off on your computer, by itself.

### Fixed

- `hm setup claude` also removes a HyperMemory connector from the Claude desktop app's own settings. The app's Code
  tab loaded it next to `hm`, so memory was searched and saved twice. Your other connectors stay.

## 2.3.16

### Security

- The hooks no longer load code from the folder your agent works in. On macOS and Linux, a project that contained a
  folder named `hypermemory_cli`, or one named like a library `hm` uses, could run its own code on every message.
  `hm install --update` or `hm setup` replaces the hook script; upgrading the package alone does not. Running `hm`
  yourself, and the hooks on Windows, were not affected.

### Changed

- The agent that saves your memories in Claude Code keeps them correct and easier to find:
  - When something is released, approved or dropped, it also follows the links between memories to find the ones that
    still give the old status. Search alone missed those.
  - Descriptions contain the words you would use to ask, next to the exact term.
  - A group of memories holds at most 10. A longer piece of work gets a group per stage.
  - The name of a memory no longer says what state something is in, because that changes.
  - Each rule you state becomes a memory of its own.

### Fixed

- The result of a job that ends in the background, such as an upload or a migration, is saved. Until now memory could
  keep saying that it was still running, because Claude was told not to save anything when such a job ended.
- Descriptions no longer show `\u0027` where an apostrophe belongs.

## 2.3.15

### Added

- Processes: work with several steps that is run again and again. The instructions for your agent say how to find a
  process in `hm overview`, how to write one (up to 15 steps in one memory, more with a memory per step), and how to
  save the progress of a run so another conversation can continue it.

### Changed

- Installing is one command and one sign-in in your browser. The installer asks nothing any more: it installs uv
  when that is missing, and waits for nothing but the sign-in. The same holds for `hm install --update` and for
  the PowerShell installer.
- `hm setup` replaces the HyperMemory plugin or MCP connector in Claude and Codex without asking, and says in one
  line what it replaced and how to undo it. Data the Codex plugin saved stays until you uninstall.
- The installer, `hm setup` and `hm uninstall` print a few lines. `--verbose` shows everything, and so does a
  failure.
- `hm cloud setup` opens one page: a new Claude cloud session with a request filled in. Press Send, and Claude
  proposes the change to your cloud environment for you to approve. An install opens it once.
- Claude's cloud environment gets a few lines instead of a script of 100. They install the hooks from this package,
  and leave a note that makes Claude tell you when that fails. A script from 2.3.14 keeps working.
- `hm uninstall` asks one question at most, and none with `--yes`. It remembers that Claude's cloud sessions are set
  up, so a later install does not open that page again.
- After an install you no longer have to restart Claude: every new conversation has HyperMemory.

## 2.3.14

### Added

- `hm cloud setup` brings HyperMemory to Claude's cloud sessions: it opens the two pages in your Claude
  account and copies what to paste, a connector address and a setup script. No API key is needed.
  The installer and `hm install --update` offer it once.
- The setup script's hooks let Claude use other tools only after it searched your memory, and end its turn
  only after it saved. `HYPERMEMORY_HOOKS=off` on the cloud environment switches them off.
  Tested in a real Claude cloud thread.
- If you belong to several organizations, Claude's cloud sessions look in your memory for the one the project
  uses, and ask once when no memory names it.
- `hm doctor` runs the prompt hook on messages as Claude projects deliver them, and shows whether the cloud
  is set up.

### Changed

- A HyperMemory connector on your Claude account is no longer reported as something to disconnect, because
  Claude's cloud sessions need it. `hm setup claude` blocks it on your computer instead, where `hm` does its
  job, so nothing is searched or saved twice. Other connectors are not touched, `hm doctor` checks the block
  and `hm uninstall` removes it.

### Fixed

- The installer no longer ends without a word on Debian and Ubuntu when there is no terminal.
- Messages in Claude projects are searched for the person's words, not for the tags around them.
- A message behind a system reminder is no longer taken for a note of the app, which skipped recall and save.
- The memory writer's own report no longer starts another save when it carries a notice about artifacts or
  arrives without the line in front of it. Before, one save could follow another without end.
- A prompt without the person's words asks Claude to search memory itself.
- When the `hm` command is missing, the hooks tell the agent, which tells you. Before, nobody saw it.
