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
