"""The capability matrix says what exists, so it is held to what exists
(Phase 1, B12).

``docs/development/capability-matrix.md`` is the one place that says what
VANTHOR ships. A document like that goes stale without anyone deciding it
should: a command is added, a test file is renamed, a gap is closed. These
tests fail when that happens, so the fix is made in the same change.

What they can't check is whether a sentence in it is *true*. That is still
a person's reading. They check that every command has a row, that the
evidence a row points at is there, and that no row is without a date or
without an owner for its gap.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

from vanthor.cli.main import build_parser

ROOT = Path(__file__).resolve().parents[2]
MATRIX = ROOT / "docs" / "development" / "capability-matrix.md"
TEXT = MATRIX.read_text(encoding="utf-8")
STATES = ("Shipped", "Restricted", "Simulated", "Removed", "Proposed", "Linux and Windows")


def _table(heading: str) -> list[list[str]]:
    """The rows of the first table under ``heading``, without its header."""
    section = TEXT.split(f"## {heading}\n", 1)[1].split("\n## ", 1)[0]
    lines = [line for line in section.splitlines() if line.startswith("|")]
    return [[cell.strip() for cell in line.strip("|").split("|")] for line in lines[2:]]


ROWS = _table("The matrix")


def test_the_matrix_has_its_five_columns_in_every_row():
    assert len(ROWS) >= 20
    for row in ROWS:
        assert len(row) == 5, row[0]
        capability, state, _evidence, _gap, _owner = row
        assert capability.startswith("**") and state.startswith(STATES), capability


def test_every_command_is_named_by_a_row():
    """A command nobody listed is a capability nobody vouched for."""
    parser = build_parser()
    commands = sorted(
        name
        for action in parser._actions
        if isinstance(action, argparse._SubParsersAction)
        for name in action.choices
    )
    assert len(commands) >= 19
    named = set(re.findall(r"`([a-z-]+)`", " ".join(row[0] for row in ROWS)))
    assert [command for command in commands if command not in named] == []


def test_every_link_of_the_matrix_leads_to_a_file_that_exists():
    links = re.findall(r"\]\(([^)#]+)(?:#[^)]*)?\)", TEXT)
    assert len(links) >= 60
    missing = [
        link
        for link in links
        if not link.startswith("http") and not (MATRIX.parent / link).resolve().is_file()
    ]
    assert missing == []


def test_every_row_has_dated_evidence_and_every_gap_has_an_owner():
    for capability, state, evidence, gap, owner in ROWS:
        if state.startswith("Proposed"):
            # Nothing is built, so there is nothing to have observed.
            assert evidence.startswith("None"), capability
        else:
            assert re.search(r"(Observed|Reported) 20\d\d-\d\d-\d\d", evidence), capability
            # Evidence that only a document vouches for is not enough for
            # something that is said to be there: a test must be named.
            assert "../../tests/" in evidence or "CI" in evidence, capability
        assert gap, capability
        if not gap.startswith("None recorded"):
            assert owner, f"the gap of {capability} has no owner"


def test_the_date_in_the_title_is_not_older_than_the_evidence():
    stated = re.search(r"\*\*Current as of (20\d\d-\d\d-\d\d)", TEXT)
    assert stated is not None
    observed = re.findall(r"Observed (20\d\d-\d\d-\d\d)", TEXT)
    assert observed and max(observed) <= stated.group(1)
