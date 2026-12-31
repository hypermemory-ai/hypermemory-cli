# Changelog

## 2.3.14

### Added

- `hm cloud setup` brings HyperMemory to Claude's cloud sessions: it opens the two pages in your Claude
  account and copies what to paste, a connector address and a setup script. No API key is needed.
  The installer and `hm install --update` offer it once.
- The setup script's hooks let Claude use other tools only after it searched your memory, and end its turn
  only after it saved. `HYPERMEMORY_HOOKS=off` on the cloud environment switches them off.
  Tested in a real Claude cloud thread.
- In the cloud Claude does not ask which of your organizations to use: it takes the one that a memory or the
  project's instructions name, and otherwise only your own memory.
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
- A prompt without the person's words asks Claude to search memory itself.
- When the `hm` command is missing, the hooks tell the agent, which tells you. Before, nobody saw it.
