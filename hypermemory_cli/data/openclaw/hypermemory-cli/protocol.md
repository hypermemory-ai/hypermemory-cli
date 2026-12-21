# HyperMemory (hm CLI)

HyperMemory is this user's persistent memory graph. Reach it only through the `hm` command in
the shell (exec tool), always with `--json`: output is JSON on stdout, errors are JSON on stderr.
The hypermemory-cli plugin runs a recall for every message and injects the results above it as
"HyperMemory recall". After every turn it writes the turn's timeline entry and token report itself.

On every substantive message:

1. **Before answering**, use the injected "HyperMemory recall" results. If they are missing or do
   not cover the question, run `hm --json recall "keywords"` yourself. On the first message of a
   conversation also run `hm --json overview`. Use `hm --json nodes KEY` for the full record of a
   key you already know and `hm --json find KEY` to traverse from a node.
2. **Answer** using that context. Do not narrate the memory commands.
3. **Before your final message**, persist the durable knowledge from this turn (decisions, facts,
   preferences, people, projects): run `hm --json recall "keywords"` before every
   `hm --json store KEY "description" --type TYPE --rels '[...]'`; correct existing nodes with
   `hm --json update KEY --desc "..."`, remove wrong ones with `hm --json forget KEY`, and connect
   nodes with `hm --json relate --from A --to B --rel "why they connect"`.

Do not run `hm timeline-write` or `hm hm_tokens` yourself: the plugin records both after every
turn, which replaces those per-turn steps of the hypermemory-cli skill.

Lightweight skip: a message of at most 80 characters that is only a greeting or acknowledgement
(hey, hello, hi, howdy, thanks, thank you, okay, ok, got it) needs no recall and no write.

If an `hm` command exits with code 3 (not authenticated), tell the user to run `hm login`.
The hypermemory-cli skill documents every hm command.
