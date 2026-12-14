"""The stored side of slice 6 (ADR-0022, section 21): what a person's
``forge sync`` read about a pushed commit, and the fix rounds a person
started.

Nothing here talks to GitHub, real or fake: these are the store's writes
and what it refuses under its write lock. No test runs a model, opens a
socket or reads the time of day (every store has its clock handed in).
The whole flow, with the fake GitHub and scripted models, is in
``tests/integration/test_cli_forge_ci.py``.
"""

from __future__ import annotations

import inspect

import pytest

from tests.forge_helpers import FORGE_ACTOR, FORGE_SCOPE, before_review, historical_stages
from tests.unit.test_forge_push import COMMIT_MADE, finish, ready, start
from tests.unit.test_forge_review import (
    checkout,  # noqa: F401 - a fixture
    db,  # noqa: F401 - a fixture
    raw,
    records,
    status,
)
from vanthor.core.errors import StorageError
from vanthor.memory import sqlite_forge
from vanthor.memory.audit import (
    FORGE_CHECKS_READ,
    FORGE_FIX_QUEUED,
    FORGE_REFUSED,
    FORGE_SYNC_FAILED,
)
from vanthor.memory.forge import CHECK_OUTCOMES, MAX_CI_FAILURE_CHARS, Checks
from vanthor.memory.knowledge import content_hash
from vanthor.memory.sqlite import LATEST_VERSION, MIGRATIONS
from vanthor.memory.sqlite_agents import CHECKS_VERSION, READABLE_VERSIONS, SQLiteAgentStore
from vanthor.memory.sqlite_forge import ForgeRefused, SQLiteForgeStore

FAILURE = "job: tests (workflow: CI), ended: failure\nfailed step(s): 2. Run pytest"
OTHER_COMMIT_MADE = "fedcba0987654321fedcba0987654321fedcba09"


def pushed(db, checkout):  # noqa: F811
    store, assignment_id = ready(db, checkout)
    start(store, assignment_id)
    finish(store, assignment_id)
    assert status(store, assignment_id) == "pushed"
    return store, assignment_id


def read(store: SQLiteForgeStore, assignment_id: str, **changes: object) -> Checks:
    values: dict = {
        "commit": COMMIT_MADE,
        "outcome": "failed",
        "runs": 1,
        "failed_runs": 1,
        "pending_runs": 0,
        "failed_jobs": 1,
        "pull_state": "open",
        "branch_state": "same",
        "failure": FAILURE,
        "log_word": "not_asked",
        "actor": FORGE_ACTOR,
    } | changes
    return store.record_checks(FORGE_SCOPE, assignment_id, **values)


def kinds(db) -> list[str]:  # noqa: F811
    return [kind for kind, _data in records(db)]


# ================================================================ migration 20
def test_migration_20_adds_two_tables_and_changes_none():
    assert LATEST_VERSION == 25 and CHECKS_VERSION == 20 and {19, 20} <= READABLE_VERSIONS
    migration = MIGRATIONS[19]
    statements = [" ".join(s.split()) for s in migration.statements]
    assert migration.version == 20 and statements[-1] == "PRAGMA user_version = 20"
    assert [s.split("(")[0].strip() for s in statements[:-1]] == [
        "CREATE TABLE forge_checks",
        "CREATE TABLE forge_rounds",
    ]
    # No ALTER: a version 19 database is read as it is.
    assert not any("ALTER" in s or "DROP" in s for s in statements)
    # No column a token or a log's address could be put in.
    text = " ".join(statements).lower()
    for word in ("token", "secret", "password", "authoriz", "url", "address", "location"):
        assert word not in text, word


def test_a_look_at_a_version_19_database_finds_no_ci_and_no_round(db, checkout, monkeypatch):  # noqa: F811
    """Section 21: migration 20 adds two tables and changes none. A
    version 19 database is read as it is, and a look never brings it up
    to date."""
    with historical_stages(db, monkeypatch, 19):
        store, assignment_id = ready(db, checkout)
        start(store, assignment_id)
        finish(store, assignment_id)
    assert raw(db, "PRAGMA user_version") == [(19,)]
    schema = raw(db, "SELECT type, name, sql FROM sqlite_master ORDER BY name")
    looking = SQLiteForgeStore(db, read_only=True)
    assert looking.get_checks(FORGE_SCOPE, assignment_id) is None
    assert looking.list_rounds(FORGE_SCOPE, assignment_id) == ()
    found = looking.get_assignment(FORGE_SCOPE, assignment_id)
    assert found is not None and found.status == "pushed"
    assert looking.get_push(FORGE_SCOPE, assignment_id) is not None
    assert raw(db, "PRAGMA user_version") == [(19,)]
    assert raw(db, "SELECT type, name, sql FROM sqlite_master ORDER BY name") == schema
    SQLiteForgeStore(db)
    assert raw(db, "PRAGMA user_version") == [(LATEST_VERSION,)]
    after = raw(db, "SELECT type, name, sql FROM sqlite_master ORDER BY name")
    # Nothing that was there changed (`before_review` leaves out the two
    # new tables, and here nothing else: this database had migration 18).
    assert [row for row in after if "forge_checks" not in row[1] and "forge_rounds" not in row[1]]
    assert before_review(after) == before_review(schema)


# ================================================================ what was read
def test_what_was_read_is_stored_once_per_commit_and_moves_the_assignment(db, checkout):  # noqa: F811
    store, assignment_id = pushed(db, checkout)
    assert store.get_checks(FORGE_SCOPE, assignment_id) is None
    assert frozenset({"passed", "failed", "pending", "none"}) == CHECK_OUTCOMES

    first = read(store, assignment_id, outcome="pending", failed_runs=0, failed_jobs=0, failure="",
                 pending_runs=1, log_word="")  # fmt: skip
    assert (first.outcome, first.reads, first.failure) == ("pending", 1, "")
    assert status(store, assignment_id) == "pushed"

    failed = read(store, assignment_id)
    assert (failed.outcome, failed.reads, failed.round) == ("failed", 2, 0)
    assert failed.failure == FAILURE and failed.failure_sha256 == content_hash(FAILURE)
    assert status(store, assignment_id) == "checks_failed"

    passed = read(store, assignment_id, outcome="passed", failed_runs=0, failed_jobs=0,
                  failure="", log_word="")  # fmt: skip
    assert (passed.outcome, passed.failure, passed.failure_sha256) == ("passed", "", "")
    assert status(store, assignment_id) == "checks_passed"
    # A result that is not a failure keeps no text, whatever it was handed.
    kept = read(store, assignment_id, outcome="passed", failed_runs=0, failed_jobs=0)
    assert (kept.failure, kept.failure_sha256) == ("", "")
    # A later look that finds CI running again: pushed, as it is.
    read(store, assignment_id, outcome="none", runs=0, failed_runs=0, failed_jobs=0, failure="",
         log_word="")  # fmt: skip
    assert status(store, assignment_id) == "pushed"
    # One row for the commit, written over by each look.
    assert raw(db, "SELECT COUNT(*) FROM forge_checks") == [(1,)]

    read_records = [data for kind, data in records(db) if kind == FORGE_CHECKS_READ]
    assert [data["outcome"] for data in read_records] == [
        "pending",
        "failed",
        "passed",
        "passed",
        "none",
    ]
    # A record has counts, words and the length of the text: never the text.
    assert read_records[1]["failure_chars"] == len(FAILURE)
    assert "Run pytest" not in str(read_records)


def test_a_result_is_recorded_only_for_the_commit_that_is_pushed(db, checkout):  # noqa: F811
    store, assignment_id = ready(db, checkout)
    # Not pushed at all.
    with pytest.raises(ForgeRefused) as caught:
        read(store, assignment_id)
    assert caught.value.reason == "not_pushed"
    start(store, assignment_id)
    # Started, and not recorded as done.
    with pytest.raises(ForgeRefused) as caught:
        read(store, assignment_id)
    assert caught.value.reason == "not_pushed"
    finish(store, assignment_id)
    # Another commit than the one that was pushed.
    with pytest.raises(ForgeRefused) as caught:
        read(store, assignment_id, commit=OTHER_COMMIT_MADE)
    assert caught.value.reason == "commit_changed"
    assert store.get_checks(FORGE_SCOPE, assignment_id) is None
    assert status(store, assignment_id) == "pushed"
    refused = [data for kind, data in records(db) if kind == FORGE_REFUSED]
    assert [data["what"] for data in refused if data["what"] == "sync"] == ["sync"] * 3


@pytest.mark.parametrize(
    "changes",
    [
        {"outcome": "green"},
        {"outcome": "merged"},
        {"pull_state": "approved"},
        {"branch_state": "forced"},
        {"log_word": "https://evil.example/log"},
        {"runs": -1},
        {"failed_jobs": True},
        {"commit": "not-a-commit"},
        {"failure": "x" * (MAX_CI_FAILURE_CHARS + 1)},
        {"failure": "café"},
        {"failure": "line\x1b[31m"},
        {"failure": "tab\there"},
        # A failure has a text, and nothing else has one.
        {"failure": ""},
    ],
)
def test_the_store_holds_what_it_is_handed_to_words_counts_and_plain_text(db, checkout, changes):  # noqa: F811
    store, assignment_id = pushed(db, checkout)
    before = kinds(db)
    with pytest.raises((ForgeRefused, StorageError, ValueError)):
        read(store, assignment_id, **changes)
    assert store.get_checks(FORGE_SCOPE, assignment_id) is None
    assert status(store, assignment_id) == "pushed"
    assert FORGE_CHECKS_READ not in kinds(db)[len(before) :]


def test_a_sync_that_read_nothing_leaves_one_word_and_no_text(db, checkout):  # noqa: F811
    store, assignment_id = pushed(db, checkout)
    store.fail_sync(
        FORGE_SCOPE, assignment_id, reason="forbidden", step="runs", http_status=403,
        actor=FORGE_ACTOR,
    )  # fmt: skip
    (data,) = [data for kind, data in records(db) if kind == FORGE_SYNC_FAILED]
    assert (data["reason"], data["step"], data["http_status"]) == ("forbidden", "runs", 403)
    # A word that is not of the set, or a step that is not a short name,
    # is recorded as an invalid answer and never as it was handed in.
    store.fail_sync(
        FORGE_SCOPE, assignment_id, reason="GitHub said: ha", step="x y; DROP", actor=FORGE_ACTOR
    )
    (_first, second) = [data for kind, data in records(db) if kind == FORGE_SYNC_FAILED]
    assert (second["reason"], second["step"]) == ("invalid_response", "unknown")
    assert "ha" not in str(second) and "DROP" not in str(second)
    assert status(store, assignment_id) == "pushed"
    names = set(inspect.signature(SQLiteForgeStore.fail_sync).parameters)
    assert not {"message", "said", "body", "token", "headers"} & names


# ================================================================ a fix round
def fix(store: SQLiteForgeStore, assignment_id: str, **changes: object):
    assignment = store.get_assignment(FORGE_SCOPE, assignment_id)
    checks = store.get_checks(FORGE_SCOPE, assignment_id)
    assert assignment is not None and assignment.approval is not None
    coder = SQLiteAgentStore(store.path).get_agent(FORGE_SCOPE, assignment.config.roles.coder)
    assert coder is not None
    values: dict = {
        "expected_failure_sha256": "" if checks is None else checks.failure_sha256,
        "expected_coder_revision": coder.revision,
        "base_commit": assignment.approval.base_commit,
        "actor": FORGE_ACTOR,
        "confirmation": "interactive",
    } | changes
    return store.start_fix(FORGE_SCOPE, assignment_id, **values)


def refused_fix(store: SQLiteForgeStore, assignment_id: str, **changes: object) -> str:
    with pytest.raises(ForgeRefused) as caught:
        fix(store, assignment_id, **changes)
    return caught.value.reason


def test_a_fix_round_follows_a_failure_that_was_read_and_shown(db, checkout):  # noqa: F811
    store, assignment_id = pushed(db, checkout)
    # Nothing read yet, then read as passed: no failure to fix.
    assert refused_fix(store, assignment_id, expected_failure_sha256="0" * 64) == "no_failure"
    read(store, assignment_id, outcome="passed", failed_runs=0, failed_jobs=0, failure="",
         log_word="")  # fmt: skip
    assert refused_fix(store, assignment_id, expected_failure_sha256="0" * 64) == "no_failure"
    read(store, assignment_id)
    # Another text than the one a person was shown.
    assert refused_fix(store, assignment_id, expected_failure_sha256="0" * 64) == "failure_changed"
    assert status(store, assignment_id) == "checks_failed"
    assert store.list_rounds(FORGE_SCOPE, assignment_id) == ()

    # The new approval replaces the previous work task's revision.
    queue = SQLiteAgentStore(db)
    coder = queue.get_agent(FORGE_SCOPE, "coder")
    queue.update_agent(
        FORGE_SCOPE,
        "coder",
        expected_revision=coder.revision,
        config=coder.config.model_copy(update={"max_tool_calls": 99}),
        actor=FORGE_ACTOR,
        confirmation="preapproved",
    )
    working, round_ = fix(store, assignment_id)
    revision = queue.get_agent(FORGE_SCOPE, "coder").revision
    assert revision != coder.revision
    assert queue.blocked_assignment(FORGE_SCOPE, round_.task_id, revision) is None
    assert queue.blocked_assignment(FORGE_SCOPE, round_.task_id, coder.revision) == assignment_id
    assert working.status == "working"
    assert (round_.round, round_.parent_commit, round_.pull_number) == (1, COMMIT_MADE, 7)
    assert round_.failure_sha256 == content_hash(FAILURE) and round_.pushed_commit == ""
    assert store.list_rounds(FORGE_SCOPE, assignment_id) == (round_,)
    (data,) = [data for kind, data in records(db) if kind == FORGE_FIX_QUEUED]
    assert (data["round"], data["commit"], data["pull_request"]) == (1, COMMIT_MADE, 7)
    assert "Run pytest" not in str(data)
    # The coder's task is asked with the failure, between lines of a token.
    (objective,) = raw(db, "SELECT objective FROM agent_tasks WHERE id = ?", round_.task_id)[0]
    assert "This is fix round 1 of at most 3." in objective and FAILURE in objective
    # A round that is started is not started again.
    assert refused_fix(store, assignment_id) in {"no_failure", "wrong_status"}
    assert len(store.list_rounds(FORGE_SCOPE, assignment_id)) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"pull_state": "merged"},
        {"pull_state": "closed"},
        {"pull_state": "unknown"},
        {"branch_state": "moved"},
        {"branch_state": "gone"},
    ],
)
def test_no_round_is_started_for_a_pull_request_or_a_branch_that_changed(db, checkout, changes):  # noqa: F811
    """Review of slice 6, M2: a round whose commit could never be pushed.
    The store refuses it under its lock, whatever the command checked."""
    store, assignment_id = pushed(db, checkout)
    read(store, assignment_id, **changes)
    assert status(store, assignment_id) == "checks_failed"
    assert refused_fix(store, assignment_id) == "pull_changed"
    assert store.list_rounds(FORGE_SCOPE, assignment_id) == ()
    assert FORGE_FIX_QUEUED not in kinds(db)
    refused = [data for kind, data in records(db) if kind == FORGE_REFUSED]
    assert (refused[-1]["what"], refused[-1]["reason"]) == ("fix", "pull_changed")
    # Read again as it should be: the round starts.
    read(store, assignment_id)
    assert fix(store, assignment_id)[1].round == 1


def test_the_statements_of_slice_6_delete_nothing_and_name_the_scope():
    statements = {
        name: " ".join(str(value).split())
        for name, value in vars(sqlite_forge).items()
        if name.startswith("_SQL_")
        and ("forge_checks" in str(value) or "forge_rounds" in str(value))
    }
    assert len(statements) >= 5
    for name, statement in statements.items():
        assert not statement.startswith("DELETE"), name
        assert "user_id" in statement and "workspace_id" in statement, name
    # A round's commit is written once.
    assert statements["_SQL_ROUND_PUSHED"].endswith("AND pushed_commit = ''")
    # Text is read as bytes and checked, never as SQLite decodes it.
    assert "CAST(failure AS BLOB)" in statements["_SQL_GET_CHECKS"]
