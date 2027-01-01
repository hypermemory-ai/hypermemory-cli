"""The memory-writer agent and the parent's SUMMARY format that `hm setup` installs for Claude Code.

Ports the hm-plugins-claude 2.14.0 / 2.15.0 writer rules to hm commands. Every command and flag the
text names is checked against the CLI by test_setup_command_refs; these tests pin the rules themselves.
"""

from __future__ import annotations

import re

from hypermemory_cli.setup import content

WRITER = content.writer_agent()
BLOCK = content.claude_block()


def test_writer_front_matter_runs_through_bash():
    assert WRITER.startswith("---\nname: hypermemory-memory-writer\n")
    assert "\ntools: Bash\n" in WRITER


def test_parent_block_carries_the_sectioned_summary():
    for section in content.SUMMARY_SECTIONS:
        assert f"\n{section}: <" in BLOCK, section
    assert "old → new" in BLOCK
    assert "TOKENS:" in BLOCK
    assert "keep the lines apart" in BLOCK


def test_writer_splits_the_summary_and_writes_descriptions_right_the_first_time():
    assert "**Split the summary into nodes**" in WRITER
    assert "two rules are two nodes" in WRITER
    assert "80-300 characters" in WRITER and "50-300" not in WRITER
    assert "**Lead with the point:**" in WRITER
    assert "**No machine details:**" in WRITER
    assert "**The user's words:**" in WRITER
    assert 'Never append "UPDATE:" or "COMPLETE:"' in WRITER


def test_writer_passes_the_session_id_on_recall_and_store():
    assert '`hm recall "keywords from the summary" --session-id SESSION_ID`' in WRITER
    assert re.search(r"`hm store KEY [^`]*--session-id SESSION_ID`", WRITER)
    assert "as `--session-id` on every `hm recall` and\n`hm store`" in WRITER


def test_writer_propagates_status_and_value_changes():
    assert "**Propagate every change**" in WRITER
    assert "**What counts:** present-tense claims and open items" in WRITER
    assert "**Existing keys with a status word**" in WRITER
    assert "name the subject, never its status" in WRITER


def test_writer_finds_old_statuses_through_links_because_search_does_not_read_them():
    step = WRITER.split("4. **Propagate every change**", 1)[1].split("\n5. ", 1)[0]
    assert "`hm recall` does not read that field" in step
    # --max 20 keeps the output small enough for the agent to read in one piece.
    assert "`hm find KEY --depth 1 --max 20`" in step
    assert "on the options they passed over" in step
    assert "**Changed behaviour or rule:**" in step


def test_writer_escapes_apostrophes_only_inside_json():
    rule = WRITER.split("Two kinds of quotes", 1)[1].split("A hook checks your work", 1)[0]
    plain, json_part = rule.split("- **Single quotes**", 1)
    assert 'Write a plain apostrophe: `"the user\'s rule"`' in plain
    assert "`--desc`, `--rel` and timeline text" in plain
    # The installed file must show the six characters, not an apostrophe the template already decoded.
    assert '\'{"note":"the user\\u0027s rule"}\'' in json_part
    # No example elsewhere may teach the escape in a double-quoted text.
    assert not re.search(r'"[^"{}\n]*\\u0027[^"{}\n]*"(?!\})', WRITER.replace(rule, ""))


def test_writer_uses_everyday_words_and_keys_without_a_state():
    assert "- **Everyday words:**" in WRITER
    keys = WRITER.split("## Key format", 1)[1].split("\n## ", 1)[0]
    for word in ("_proposed", "_blocked", "_untested", "_unproven", "_not_deployed", "_still_on_..."):
        assert f"`{word}`" in keys, word
    assert "A fact whose value changes is one node that you\nupdate" in keys


def test_writer_keeps_groups_at_ten_participants_or_fewer():
    section = WRITER.split("### Hyperedges (3+ participants)", 1)[1].split("\n## ", 1)[0]
    assert "**A group never grows past 10 participants.**" in section
    assert "reuse it while it has fewer than 10 participants" in WRITER
    assert "never\n   add to it, and never split it" in section
    assert "`{work}_{stage}_{yyyy_mm_dd}`" in section
    assert "unless the result would have more than 10\n   participants" in section
    assert "5+ nodes in one joint fact" not in section


def test_writer_replaces_node_data_whole_and_rewords_edge_labels_through_semantic_relationship():
    assert "`--data` is **replaced as a whole**: read the node with `hm nodes KEY`" in WRITER
    assert "On an edge, `--data` fields are merged." in WRITER
    assert """--data '{"semantic_relationship":"..."}'""" in WRITER
    assert "`hm forget --edge-id EDGE_ID`" in WRITER


def test_writer_checks_conflicts_against_entities_and_standing_rules():
    assert "**This turn has evidence:**" in WRITER and "**This turn has no evidence:**" in WRITER
    assert "`data.open_conflict`" in WRITER
    assert "Older rules are not always typed `preference`" in WRITER


def test_writer_finds_and_reuses_the_work_hyperedge():
    section = WRITER.split("### Finding and keeping the work's hyperedge", 1)[1].split("\n## ", 1)[0]
    assert "`hm recall` returns nodes, never hyperedges" in section
    assert "`hm relationships KEY`" in section and "`hyperedge_id`" in section
    assert "`hm update`\n   cannot change a hyperedge" in section
    # Same label and participants is the same hyperedge: the old one goes only when a new id was created,
    # and a description-only correction gets today's date in its label so it is new.
    assert "an `entity_id` different from the old `hyperedge_id`" in section
    assert "delete nothing" in section
    assert "give the replacement today's date in its label" in section
    assert '"The same work" means' in section
    assert "80-300 characters" in section
    assert "`{work}_{yyyy_mm_dd}`" in WRITER
    assert "count the nodes of this piece of work" in WRITER
