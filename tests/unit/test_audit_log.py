"""The audit log and the workspace policy store (ADR-0018)."""

from __future__ import annotations

import contextlib
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from vanthor.core.errors import PolicyConflict, StorageError
from vanthor.memory import (
    AuditEntry,
    AuditLog,
    PolicyStore,
    Scope,
    SQLiteSecurityStore,
    SQLiteSessionStore,
    read_stored_policy,
)
from vanthor.memory.audit import GENESIS_HASH, record_hash, verify_chain
from vanthor.memory.sqlite import LATEST_VERSION
from vanthor.memory.sqlite_security import has_security_tables

A = Scope(user_id="colt", workspace_id="personal")
B = Scope(user_id="colt", workspace_id="household")


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "data" / "vanthor.db"


@pytest.fixture
def store(db: Path) -> SQLiteSecurityStore:
    return SQLiteSecurityStore(db)


def entry(type_: str = "policy.allowed", **data: object) -> AuditEntry:
    return AuditEntry(type=type_, actor="runtime", execution_id="exe_1", data=data)


def raw(db: Path, sql: str, *parameters: object) -> list[tuple[object, ...]]:
    with contextlib.closing(sqlite3.connect(db)) as connection, connection:
        return connection.execute(sql, parameters).fetchall()


def without_triggers(db: Path) -> None:
    raw(db, "DROP TRIGGER audit_log_no_update")
    raw(db, "DROP TRIGGER audit_log_no_delete")


# ---------------------------------------------------------------- entries
def test_the_store_implements_both_protocols(store):
    assert isinstance(store, AuditLog) and isinstance(store, PolicyStore)


@pytest.mark.parametrize("bad", ["", "Policy.allowed", "policy", "policy.", "a b.c", "policy..x"])
def test_an_entry_needs_a_dotted_lowercase_type(bad):
    with pytest.raises(ValidationError):
        AuditEntry(type=bad, actor="runtime")


def test_an_entry_refuses_data_that_is_not_small_plain_json():
    with pytest.raises(ValidationError, match="plain JSON"):
        AuditEntry(type="policy.allowed", actor="runtime", data={"x": object()})
    with pytest.raises(ValidationError, match="4000"):
        AuditEntry(type="policy.allowed", actor="runtime", data={"x": "y" * 5000})
    with pytest.raises(ValidationError):
        AuditEntry(type="policy.allowed", actor="")


# ---------------------------------------------------------------- appending
def test_records_are_numbered_and_chained_per_scope(store):
    first = store.append(A, entry(tool="calculator"))
    second = store.append(A, entry("policy.denied", tool="shell"))
    other = store.append(B, entry(tool="calculator"))
    assert (first.sequence, second.sequence, other.sequence) == (1, 2, 1)
    assert first.previous_hash == GENESIS_HASH and other.previous_hash == GENESIS_HASH
    assert second.previous_hash == first.hash
    # The same event in two workspaces is two different records.
    assert first.hash != other.hash
    assert first.data == {"tool": "calculator"} and first.execution_id == "exe_1"
    assert first.timestamp.tzinfo is not None


def test_a_record_is_what_was_written(store):
    written = store.append(A, entry(tool="calculator", note="é ✓"))
    (read,) = store.list_records(A)
    assert read == written


def test_list_returns_the_newest_records_oldest_first(store):
    for number in range(5):
        store.append(A, entry(n=number))
    assert [r.data["n"] for r in store.list_records(A, limit=3)] == [2, 3, 4]
    assert [r.sequence for r in store.list_records(A)] == [1, 2, 3, 4, 5]
    assert store.list_records(B) == ()
    for bad in (0, -1, 10_001):
        with pytest.raises(ValueError):
            store.list_records(A, limit=bad)


def test_list_can_filter_by_type_prefix_and_the_prefix_is_not_a_pattern(store):
    store.append(A, entry("policy.allowed"))
    store.append(A, entry("plugin.enabled"))
    store.append(A, entry("policy.denied"))
    assert [r.type for r in store.list_records(A, type_prefix="policy.")] == [
        "policy.allowed",
        "policy.denied",
    ]
    assert [r.type for r in store.list_records(A, type_prefix="plugin")] == ["plugin.enabled"]
    # LIKE's wildcards are escaped: "%" and "_" match only themselves.
    assert store.list_records(A, type_prefix="%") == ()
    assert store.list_records(A, type_prefix="p_licy") == ()


def test_the_clock_is_recorded_and_hashed(db):
    moment = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
    store = SQLiteSecurityStore(db, clock=lambda: moment)
    record = store.append(A, entry())
    assert record.timestamp == moment
    assert record.hash == record_hash(
        A,
        sequence=1,
        timestamp=moment.isoformat(),
        type_="policy.allowed",
        actor="runtime",
        execution_id="exe_1",
        data_json="{}",
        previous_hash=GENESIS_HASH,
    )


# ---------------------------------------------------------------- append-only
def test_the_store_has_no_way_to_change_or_remove_a_record():
    public = {name for name in dir(SQLiteSecurityStore) if not name.startswith("_")}
    assert public == {"append", "list_records", "verify", "get_policy", "put_policy", "path"}


def test_sql_cannot_update_or_delete_an_audit_record(store, db):
    store.append(A, entry(tool="calculator"))
    for statement in ("UPDATE audit_log SET actor = 'nobody'", "DELETE FROM audit_log"):
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            raw(db, statement)
    assert store.verify(A).ok and len(store.list_records(A)) == 1


# ---------------------------------------------------------------- the chain
def test_an_untouched_log_verifies_and_reports_its_head(store):
    assert store.verify(A).model_dump() == {
        "ok": True,
        "records": 0,
        "head": GENESIS_HASH,
        "broken_at": None,
        "problem": None,
    }
    last = [store.append(A, entry(n=n)) for n in range(4)][-1]
    status = store.verify(A)
    assert status.ok and status.records == 4 and status.head == last.hash


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("data", '{"tool":"shell"}'),
        ("actor", "os:somebody-else"),
        ("type", "policy.denied"),
        ("created_at", "2020-01-01T00:00:00+00:00"),
        ("execution_id", "exe_other"),
    ],
)
def test_an_edited_record_is_found(store, db, column, value):
    for number in range(4):
        store.append(A, entry(tool="calculator", n=number))
    without_triggers(db)
    raw(db, f"UPDATE audit_log SET {column} = ? WHERE sequence = 2", value)  # noqa: S608
    status = store.verify(A)
    assert (
        not status.ok
        and status.broken_at == 2
        and "changed after it was written" in str(status.problem)
    )


def test_a_removed_or_reordered_record_is_found(store, db):
    for number in range(4):
        store.append(A, entry(n=number))
    store.append(B, entry())
    without_triggers(db)
    raw(db, "DELETE FROM audit_log WHERE workspace_id = 'personal' AND sequence = 2")
    status = store.verify(A)
    assert not status.ok and status.broken_at == 2 and "missing" in str(status.problem)
    # Renumbering to hide the gap doesn't help: the links no longer fit.
    raw(db, "UPDATE audit_log SET sequence = 2 WHERE workspace_id = 'personal' AND sequence = 3")
    raw(db, "UPDATE audit_log SET sequence = 3 WHERE workspace_id = 'personal' AND sequence = 4")
    status = store.verify(A)
    assert not status.ok and status.broken_at == 2
    assert "does not follow" in str(status.problem)
    assert store.verify(B).ok  # another workspace's chain is its own


def test_a_record_copied_from_another_workspace_is_found(store, db):
    store.append(A, entry(tool="calculator"))
    store.append(B, entry(tool="calculator"))
    without_triggers(db)
    row = raw(db, "SELECT * FROM audit_log WHERE workspace_id = 'household'")[0]
    raw(db, "DELETE FROM audit_log WHERE workspace_id = 'personal'")
    raw(
        db, "INSERT INTO audit_log VALUES (?, 'personal', ?, ?, ?, ?, ?, ?, ?, ?)", row[0], *row[2:]
    )
    assert not store.verify(A).ok


def test_what_the_chain_cannot_see_is_documented_by_a_test(store, db):
    """The limits are real. Cutting off the end and rewriting everything
    both verify, which is why `audit verify` prints the head hash."""
    records = [store.append(A, entry(n=n)) for n in range(3)]
    without_triggers(db)
    raw(db, "DELETE FROM audit_log WHERE sequence = 3")
    truncated = store.verify(A)
    assert truncated.ok and truncated.records == 2
    assert truncated.head == records[1].hash != records[2].hash  # only the head tells


def test_a_stored_record_that_is_not_valid_is_a_storage_error(store, db):
    store.append(A, entry())
    without_triggers(db)
    raw(db, "UPDATE audit_log SET data = 'not json'")
    with pytest.raises(StorageError, match="not a valid stored record"):
        store.list_records(A)
    raw(db, "UPDATE audit_log SET data = '[1]'")
    with pytest.raises(StorageError, match="audit record 1"):
        store.list_records(A)
    assert not store.verify(A).ok  # verify reads the strings and still answers


def test_verify_chain_names_the_first_problem_only():
    rows = []
    previous = GENESIS_HASH
    for sequence in (1, 2, 3):
        digest = record_hash(
            A,
            sequence=sequence,
            timestamp="t",
            type_="policy.allowed",
            actor="runtime",
            execution_id="",
            data_json="{}",
            previous_hash=previous,
        )
        rows.append((sequence, "t", "policy.allowed", "runtime", "", "{}", previous, digest))
        previous = digest
    assert verify_chain(A, rows).ok
    assert not verify_chain(B, rows).ok  # the scope is part of every hash
    assert verify_chain(A, rows[1:]).broken_at == 1


# ---------------------------------------------------------------- policies
def test_a_policy_and_its_audit_record_are_stored_together(store):
    assert store.get_policy(A) is None
    stored, record = store.put_policy(A, '{"version":1}', audit=entry("policy.changed", to="allow"))
    assert stored.document == '{"version":1}' and stored.scope == A and stored.revision
    assert record.sequence == 1 and record.type == "policy.changed"
    assert store.get_policy(A) == stored
    assert store.get_policy(B) is None and store.list_records(B) == ()


def test_a_policy_write_needs_the_revision_it_read(store):
    first, _ = store.put_policy(A, '{"version":1}', audit=entry("policy.changed"))
    with pytest.raises(PolicyConflict, match="changed by another command"):
        store.put_policy(A, '{"version":1,"x":1}', audit=entry("policy.changed"))
    with pytest.raises(PolicyConflict):
        store.put_policy(A, "{}", expected_revision="stale", audit=entry("policy.changed"))
    # Refused writes left no policy change and no audit record behind.
    assert store.get_policy(A) == first and len(store.list_records(A)) == 1
    second, record = store.put_policy(
        A, '{"version":1,"x":2}', expected_revision=first.revision, audit=entry("policy.changed")
    )
    assert second.revision != first.revision and record.sequence == 2


def test_a_failed_audit_write_takes_the_policy_change_with_it(store, db, monkeypatch):
    def broken(*args: object, **kwargs: object) -> object:
        raise StorageError("disk full")

    monkeypatch.setattr(store, "_append", broken)
    with pytest.raises(StorageError, match="disk full"):
        store.put_policy(A, '{"version":1}', audit=entry("policy.changed"))
    assert store.get_policy(A) is None


def test_a_policy_document_has_a_size_limit(store):
    with pytest.raises(StorageError, match="characters"):
        store.put_policy(A, "x" * 300_000, audit=entry("policy.changed"))
    with pytest.raises(StorageError):
        store.put_policy(A, "", audit=entry("policy.changed"))


def test_a_stored_policy_row_that_is_not_valid_is_a_storage_error(store, db):
    store.put_policy(A, '{"version":1}', audit=entry("policy.changed"))
    raw(db, "UPDATE workspace_policies SET updated_at = 'yesterday'")
    with pytest.raises(StorageError, match="stored policy"):
        store.get_policy(A)


# ---------------------------------------------------------------- reading without creating
def test_reading_a_policy_creates_and_migrates_nothing(db, monkeypatch):
    assert read_stored_policy(db, A) is None and not has_security_tables(db)
    assert not db.exists() and not db.parent.exists()

    # A database from before policies existed: sessions only.
    with monkeypatch.context() as patch:
        from vanthor.memory.sqlite import MIGRATIONS

        patch.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:3])
        patch.setattr("vanthor.memory.sqlite.LATEST_VERSION", 3)
        SQLiteSessionStore(db)
    before = db.read_bytes()
    assert read_stored_policy(db, A) is None and not has_security_tables(db)
    assert db.read_bytes() == before

    # Opening the store upgrades it in place, and then there is something to read.
    store = SQLiteSecurityStore(db)
    assert raw(db, "PRAGMA user_version") == [(LATEST_VERSION,)]
    assert has_security_tables(db) and read_stored_policy(db, A) is None
    stored, _ = store.put_policy(A, '{"version":1}', audit=entry("policy.changed"))
    assert read_stored_policy(db, A) == stored and read_stored_policy(db, B) is None


def test_a_file_that_is_not_a_database_is_a_storage_error(tmp_path):
    path = tmp_path / "vanthor.db"
    path.write_bytes(b"this is not a database, " * 100)
    with pytest.raises(StorageError):
        read_stored_policy(path, A)
