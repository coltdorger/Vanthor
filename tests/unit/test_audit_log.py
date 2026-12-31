"""The audit log and the workspace policy store (ADR-0018)."""

from __future__ import annotations

import contextlib
import itertools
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


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_a_number_that_is_not_json_is_refused(value):
    """Review finding L8. Python writes these as ``NaN`` and ``Infinity``,
    which no JSON parser has to accept: a record another tool can't read."""
    from vanthor.memory.audit import arguments_digest, canonical_json

    with pytest.raises(ValueError, match="not JSON compliant"):
        canonical_json({"a": [value]})
    with pytest.raises(ValidationError, match="plain JSON"):
        entry(ratio=value)
    with pytest.raises(ValueError, match="not JSON compliant"):
        arguments_digest(b"k" * 32, {"a": value})
    assert canonical_json({"b": 1.5, "a": None}) == '{"a":null,"b":1.5}'


def test_the_argument_digest_is_keyed():
    """Review finding M3. A plain SHA-256 of ``{"confirm": true}`` is the
    same in every log and can be looked up. An HMAC is not, without the key."""
    import hashlib
    import hmac

    from vanthor.memory.audit import arguments_digest, canonical_json

    arguments = {"confirm": True, "pin": 1234}
    one, two = arguments_digest(b"a" * 32, arguments), arguments_digest(b"b" * 32, arguments)
    plain = hashlib.sha256(canonical_json(arguments).encode()).hexdigest()
    assert len({one, two, plain}) == 3
    assert one == arguments_digest(b"a" * 32, {"pin": 1234, "confirm": True})  # canonical
    assert one == hmac.new(b"a" * 32, b'{"confirm":true,"pin":1234}', "sha256").hexdigest()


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
    assert public == {
        "append",
        "list_records",
        "newest_with_field",
        "verify",
        # `vanthor audit export` (ADR-0024, slice 8): it reads the records
        # and adds one that says so. It changes and removes none.
        "export_records",
        "get_policy",
        "put_policy",
        "path",
    }


def test_sql_cannot_update_or_delete_an_audit_record(store, db):
    store.append(A, entry(tool="calculator"))
    for statement in ("UPDATE audit_log SET actor = 'nobody'", "DELETE FROM audit_log"):
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            raw(db, statement)
    assert store.verify(A).ok and len(store.list_records(A)) == 1


def test_an_insert_cannot_replace_an_audit_record(store, db):
    """Review finding L3. ``INSERT OR REPLACE`` removes the old row to make
    room, and SQLite runs no DELETE trigger for that removal: a record could
    be overwritten by an insert, with both append-only triggers in place."""
    first = store.append(A, entry(tool="calculator"))
    store.append(B, entry(tool="calculator"))
    forged = ("colt", "personal", 1, "t", "policy.allowed", "os:nobody", "", "{}", "0" * 64, "f")
    for verb in ("INSERT OR REPLACE", "REPLACE", "INSERT OR IGNORE", "INSERT"):
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            raw(db, f"{verb} INTO audit_log VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", *forged)
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        raw(
            db,
            "INSERT INTO audit_log VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT DO UPDATE SET actor = 'os:nobody'",
            *forged,
        )
    assert store.list_records(A) == (first,) and store.verify(A).ok
    # Appending is still an insert, and still works, in both scopes.
    assert store.append(A, entry(tool="calculator")).sequence == 2
    assert store.append(B, entry(tool="calculator")).sequence == 2


def test_a_database_from_before_the_third_trigger_gets_it(db, monkeypatch):
    from vanthor.memory.sqlite import MIGRATIONS

    with monkeypatch.context() as patch:
        patch.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:4])
        patch.setattr("vanthor.memory.sqlite.LATEST_VERSION", 4)
        old = SQLiteSecurityStore(db)
        old.append(A, entry(n=1))
        raw(db, "INSERT OR REPLACE INTO audit_log SELECT * FROM audit_log")  # it was possible
    upgraded = SQLiteSecurityStore(db)
    assert raw(db, "PRAGMA user_version") == [(LATEST_VERSION,)] and LATEST_VERSION >= 5
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        raw(db, "INSERT OR REPLACE INTO audit_log SELECT * FROM audit_log")
    assert upgraded.verify(A).ok and upgraded.append(A, entry(n=2)).sequence == 2


def test_the_newest_record_with_a_field_is_found_by_its_top_level_key(store):
    assert store.newest_with_field(A, "policy_sha256") is None
    store.append(A, entry("policy.changed", policy_sha256="a" * 64))
    wanted = store.append(A, entry("plugin.enabled", policy_sha256="b" * 64))
    # Later records that only mention the name deeper down, or in a value.
    store.append(A, entry("policy.denied", reason='"policy_sha256":'))
    store.append(A, entry("policy.denied", nested={"policy_sha256": "c" * 64}))
    store.append(B, entry("policy.changed", policy_sha256="d" * 64))
    assert store.newest_with_field(A, "policy_sha256") == wanted
    assert store.newest_with_field(A, "no_such_field") is None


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


# ---------------------------------------------------------------- several processes
_WRITER = """
import sys
from pathlib import Path
from vanthor.memory import AuditEntry, Scope, SQLiteSecurityStore

path, name, count, workspace = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3]), sys.argv[4]
store = SQLiteSecurityStore(path, busy_timeout_seconds=60)
scope = Scope(user_id="colt", workspace_id=workspace)
print("ready", flush=True)
sys.stdin.readline()  # all writers start together
for number in range(count):
    store.append(
        scope,
        AuditEntry(type="policy.allowed", actor="runtime", data={"writer": name, "n": number}),
    )
"""


def test_processes_appending_at_once_build_one_unbroken_chain(db):
    """The chain is extended under the write lock, so writers in different
    processes can't both be record 5 or both follow the same hash. Run with
    real processes: threads in one process would share one SQLite library
    lock and prove less. (``subprocess`` is banned in ``src/``, not here.)"""
    import os
    import subprocess
    import sys

    writers, each = 4, 25
    source = Path(__file__).resolve().parents[2] / "src"
    environment = os.environ | {"PYTHONPATH": str(source)}
    SQLiteSecurityStore(db)  # the schema exists before the race, as in a real workspace
    processes = [
        subprocess.Popen(  # noqa: S603 - a fixed interpreter and test-chosen arguments
            [
                sys.executable,
                "-c",
                _WRITER,
                str(db),
                f"w{number}",
                str(each),
                "personal" if number < 3 else "household",
            ],
            env=environment,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for number in range(writers)
    ]
    try:
        for process in processes:
            assert process.stdout is not None and process.stdout.readline().strip() == "ready"
        for process in processes:
            assert process.stdin is not None
            process.stdin.write("go\n")
            process.stdin.flush()
        for process in processes:
            _out, errors = process.communicate(timeout=120)
            assert process.returncode == 0, errors
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()

    store = SQLiteSecurityStore(db)
    status = store.verify(A)
    assert status.ok and status.records == 3 * each, status
    records = store.list_records(A, limit=1000)
    assert [record.sequence for record in records] == list(range(1, 3 * each + 1))
    assert all(
        later.previous_hash == earlier.hash for earlier, later in itertools.pairwise(records)
    )
    # Nothing was lost, and each writer's own records are in its own order.
    for name in ("w0", "w1", "w2"):
        own = [record.data["n"] for record in records if record.data["writer"] == name]
        assert own == list(range(each))
    other = store.verify(B)
    assert other.ok and other.records == each
