"""Process interruption at the boundary between checkout bytes and the change ledger."""

from __future__ import annotations

import inspect
import json
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing

import pytest

from tests.forge_helpers import (
    FORGE_ACTOR,
    FORGE_SCOPE,
    Calls,
    approve_draft,
    approved_assignment,
    lease_of,
    make_checkout,
    refused,
    to_working,
)
from vanthor.core.errors import StorageError
from vanthor.forge import files
from vanthor.forge.changeset import assemble
from vanthor.memory import Scope, SQLiteSecurityStore
from vanthor.memory.audit import AuditEntry
from vanthor.memory.forge import ABSENT, PendingWrite
from vanthor.memory.knowledge import content_hash
from vanthor.memory.sqlite_forge import SQLiteForgeStore

# Exit the process inside the real write. No finally block, Python exception
# handler or compensating write can run. Only the disposable child exits.
_CRASH = """
import os
import sys
from pathlib import Path
from tests.forge_helpers import FORGE_SCOPE, Calls
from vanthor.forge import files
from vanthor.memory.forge import ABSENT
from vanthor.memory.sqlite_forge import SQLiteForgeStore

store = SQLiteForgeStore(Path(sys.argv[1]))
assignment = store.get_assignment(FORGE_SCOPE, sys.argv[2])
calls = Calls(store, assignment, lease_token=sys.stdin.read())
write_all = files._write_all

def interrupted(fd, data):
    write_all(fd, data[:int(sys.argv[3])])
    os._exit(73)

if sys.argv[3] == "0":
    files.write_file = lambda *args, **kwargs: os._exit(73)
else:
    files._write_all = interrupted
calls("repo_write", path="src/second.py", content="second = 2", expected_sha256=ABSENT)
"""


@pytest.mark.parametrize(
    "count", [0, 3, 10], ids=["before-publication", "torn-file", "published-before-commit"]
)
def test_interrupted_second_write_cannot_look_like_a_complete_first_write(tmp_path, count):
    root = make_checkout((tmp_path / "repo").resolve())
    db = tmp_path / "data" / "vanthor.db"
    store, assignment = approved_assignment(db, root)
    calls = Calls(store, assignment)
    first = calls("repo_write", path="src/first.py", content="first = 1", expected_sha256=ABSENT)
    assert first["written"]
    child = subprocess.run(  # noqa: S603 - fixed interpreter and script, no shell
        [sys.executable, "-c", _CRASH, str(db), assignment.id, str(count)],
        input=lease_of(db, calls.task_id),
        text=True,
        timeout=30,
        check=False,
    )
    assert child.returncode == 73
    assert (root / "src/first.py").read_bytes() == b"first = 1"
    if count:
        assert (root / "src/second.py").read_bytes() == b"second = 2"[:count]
    else:
        assert not (root / "src/second.py").exists()
    reopened = SQLiteForgeStore(db)
    rows = reopened.list_changes(FORGE_SCOPE, assignment.id)
    view = assemble(rows, assignment.approval)
    assert view.problems and view.writes == 1
    with closing(sqlite3.connect(db)) as connection:
        (intent,) = connection.execute("SELECT writes FROM forge_write_intents").fetchone()
    assert lease_of(db, calls.task_id) not in intent
    assert "lease_token" not in intent

    def recover():
        return reopened.reconcile(
            FORGE_SCOPE, assignment.id, checkout=str(root), read=lambda p: files.read_file(root, p)
        )

    # A matching intent alone is insufficient if another ledger file drifted.
    (root / "src/first.py").write_bytes(b"first = 9")
    assert not recover()
    (root / "src/first.py").write_bytes(b"first = 1")
    assert recover() is (count != 3)
    if count:
        assert (root / "src/second.py").read_bytes() == b"second = 2"[:count]
    else:
        assert not (root / "src/second.py").exists()
    if count == 3:
        assert assemble(
            reopened.list_changes(FORGE_SCOPE, assignment.id), assignment.approval
        ).problems
        # A human restores the original state (the new file was absent).
        (root / "src/second.py").unlink()
    assert recover() and recover()
    view = assemble(reopened.list_changes(FORGE_SCOPE, assignment.id), assignment.approval)
    assert not view.problems
    assert view.writes == (2 if count == 10 else 1)
    with closing(sqlite3.connect(db)) as connection:
        assert (
            connection.execute(
                "SELECT * FROM forge_write_intents WHERE writes != '' OR batch_id != ''"
            ).fetchall()
            == []
        )
        assert connection.execute(
            "SELECT count(*) FROM audit_log WHERE type = 'forge.file.written'"
        ).fetchone() == (view.writes,)


def _mark(store: SQLiteForgeStore, sandbox: bool) -> None:
    store.mark_sandbox(
        FORGE_SCOPE,
        "sandbox",
        sandbox=sandbox,
        actor=FORGE_ACTOR,
        confirmation="interactive",
        expected_revision=store.get_repo(FORGE_SCOPE, "sandbox").revision,
    )


@pytest.mark.parametrize("published", [False, True], ids=["untouched", "published"])
def test_recovery_does_not_need_the_sandbox_mark_a_person_cleared(tmp_path, published):
    """R2 of the Phase 1 review. An assignment approved for the sandbox,
    a write interrupted, and then the mark cleared. Recovery writes no
    file, so the cleared mark does not stop it: the batch is dropped or
    recorded, and the assignment can be cancelled. (Before, recovery and
    cancel both refused until the mark was set again.) The cleared mark
    still stops every further write."""
    root = make_checkout((tmp_path / "repo").resolve())
    db = tmp_path / "data" / "vanthor.db"
    store, draft = approved_assignment(db, root, approve=False)
    _mark(store, True)
    assignment = to_working(
        db, store, approve_draft(db, store, draft, start=True, sandbox_shown=True)
    )
    assert assignment.approval.sandbox
    calls = Calls(store, assignment)
    text = "a = 1"

    def interrupted() -> None:
        if published:
            (root / "src").mkdir(exist_ok=True)
            (root / "src" / "a.py").write_bytes(text.encode())
        raise KeyboardInterrupt

    write = PendingWrite(
        checkout=str(root),
        path="src/a.py",
        before_sha256=ABSENT,
        before_text=None,
        after_sha256=content_hash(text),
        after_bytes=len(text),
        task_id=calls.task_id,
        execution_id="exec-1",
        lease_token=lease_of(db, calls.task_id),
    )

    def read(name: str) -> bytes | None:
        return files.read_file(root, name)

    with pytest.raises(KeyboardInterrupt):
        store.record_write(FORGE_SCOPE, assignment.id, write, apply=interrupted, read=read)
    _mark(store, False)
    with pytest.raises(StorageError, match="--reconcile"):
        store.cancel(FORGE_SCOPE, assignment.id, actor=FORGE_ACTOR)
    assert store.reconcile(
        FORGE_SCOPE, assignment.id, checkout=str(root), read=read, actor="os:colt"
    )
    rows = store.list_changes(FORGE_SCOPE, assignment.id)
    assert [row.path for row in rows] == (["src/a.py"] if published else [])
    assert (root / "src" / "a.py").exists() is published
    (record,) = SQLiteSecurityStore(db).list_records(
        FORGE_SCOPE, limit=10, type_prefix="forge.batch."
    )
    assert (record.type, record.actor) == ("forge.batch.reconciled", "os:colt")
    assert record.data["outcome"] == ("recorded" if published else "discarded")
    # The cleared mark still stops the next write of the same run.
    again = store.record_write(
        FORGE_SCOPE,
        assignment.id,
        write.model_copy(update={"path": "src/b.py"}),
        apply=lambda: pytest.fail("nothing is written for a sandbox whose mark was cleared"),
        read=read,
    )
    assert not again.accepted and again.reason == "state"
    assert store.cancel(FORGE_SCOPE, assignment.id, actor=FORGE_ACTOR)
    assert SQLiteSecurityStore(db).verify(FORGE_SCOPE).ok


@pytest.mark.parametrize("then", ["reconciled", "another batch began"])
def test_a_writer_that_was_superseded_is_told_that_nothing_was_written(tmp_path, monkeypatch, then):
    """R8 of the Phase 1 review. A write is two transactions: the intent,
    then the file with its row. If the batch is reconciled in between (the
    checkout is untouched, so the intent is discarded), the writer is
    fenced and writes nothing. It used to be told "partial or uncertain
    write batch, inspect the checkout", which is not true of a write that
    never began: the model was sent to look for damage that is not there.
    The same when another writer's batch stands where its own was."""
    root = make_checkout((tmp_path / "repo").resolve())
    db = tmp_path / "data" / "vanthor.db"
    store, assignment = approved_assignment(db, root)
    calls = Calls(store, assignment)

    def read(name: str) -> bytes | None:
        return files.read_file(root, name)

    # Between the writer's two transactions, once.
    transaction = store._database.transaction
    writes = 0

    def between(*, write: bool):
        nonlocal writes
        writes += write
        if write and writes == 2:
            monkeypatch.setattr(store._database, "transaction", transaction)
            assert store.reconcile(
                FORGE_SCOPE, assignment.id, checkout=str(root), read=read, actor="os:colt"
            )
            if then == "another batch began":
                with closing(sqlite3.connect(db)) as connection, connection:
                    connection.execute(
                        "UPDATE forge_write_intents SET batch_id = 'other', writes = '[]'"
                    )
        return transaction(write=write)

    monkeypatch.setattr(store._database, "transaction", between)
    result = calls("repo_write", path="src/a.py", content="a = 1", expected_sha256=ABSENT)

    assert writes == 2
    message = refused(result)
    assert message.startswith("nothing was written: ") and "superseded" in message
    assert "partial" not in message and "Inspect the checkout" not in message
    assert not (root / "src" / "a.py").exists()
    assert [
        row for row in store.list_changes(FORGE_SCOPE, assignment.id) if row.id != "unknown"
    ] == []
    refusals = SQLiteSecurityStore(db).list_records(
        FORGE_SCOPE, limit=10, type_prefix="forge.refused"
    )
    assert [record.data["reason"] for record in refusals] == ["state"]
    with closing(sqlite3.connect(db)) as connection:
        left = connection.execute("SELECT batch_id FROM forge_write_intents").fetchall()
    if then == "reconciled":
        # No batch is open, so the same write goes through when asked again.
        assert left in ([], [("",)])
        again = calls("repo_write", path="src/a.py", content="a = 1", expected_sha256=ABSENT)
        assert again["written"] is True and (root / "src" / "a.py").read_text() == "a = 1"
    else:
        # The other writer's batch is not this writer's to end.
        assert left == [("other",)]


def test_a_write_is_one_file_and_no_batch_of_several_can_be_published(tmp_path):
    """R10 of the Phase 1 review. The store could publish several files
    under one intent (``remaining``), a path the coder bridge used and
    nothing has called since the bridge was removed. It published each file
    before it looked at the next: a second file that turned out not to be
    what the caller was shown left the first one written and the batch
    partial. The path is gone. A stored batch of several files is still
    read and reconciled (a database may hold one)."""
    root = make_checkout((tmp_path / "repo").resolve())
    db = tmp_path / "data" / "vanthor.db"
    store, assignment = approved_assignment(db, root)
    calls = Calls(store, assignment)

    def pending(path: str, text: str) -> PendingWrite:
        return PendingWrite(
            checkout=str(root),
            path=path,
            before_sha256=ABSENT,
            before_text=None,
            after_sha256=content_hash(text),
            after_bytes=len(text),
            task_id=calls.task_id,
            execution_id="exec-1",
            lease_token=lease_of(db, calls.task_id),
        )

    def first() -> None:
        (root / "src").mkdir(exist_ok=True)
        (root / "src" / "a.py").write_bytes(b"a = 1")

    def second() -> None:
        # What the check of the second file says when the file is not what
        # the caller was shown. Found only after the first was published.
        raise files.FileRefused("hash_mismatch", "src/b.py is not what was shown")

    assert "remaining" not in inspect.signature(store.record_write).parameters
    with pytest.raises(TypeError, match="remaining"):
        store.record_write(  # type: ignore[call-arg]
            FORGE_SCOPE,
            assignment.id,
            pending("src/a.py", "a = 1"),
            apply=first,
            read=lambda name: files.read_file(root, name),
            remaining=[(pending("src/b.py", "b = 2"), second)],
        )
    # Nothing was begun: no file, no row, no intent to reconcile.
    assert not (root / "src" / "a.py").exists()
    assert store.list_changes(FORGE_SCOPE, assignment.id) == ()

    # A batch of several files that a database already holds is still
    # resolved by reconcile: untouched files, so it is discarded.
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(
            "INSERT INTO forge_write_intents "
            "(user_id, workspace_id, assignment_id, batch_id, writes) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(user_id, workspace_id, assignment_id) "
            "DO UPDATE SET batch_id = excluded.batch_id, writes = excluded.writes",
            (
                FORGE_SCOPE.user_id,
                FORGE_SCOPE.workspace_id,
                assignment.id,
                "old",
                json.dumps(
                    [
                        pending(path, text).model_dump(mode="json")
                        for path, text in (("src/a.py", "a = 1"), ("src/b.py", "b = 2"))
                    ]
                ),
            ),
        )
    held = store.list_changes(FORGE_SCOPE, assignment.id)
    assert [(row.id, row.status) for row in held] == [
        ("src/a.py", "partial"),
        ("src/b.py", "partial"),
    ]
    assert store.reconcile(
        FORGE_SCOPE,
        assignment.id,
        checkout=str(root),
        read=lambda name: files.read_file(root, name),
    )
    assert store.list_changes(FORGE_SCOPE, assignment.id) == ()


def test_while_a_file_is_written_no_other_writer_of_the_database_gets_in(tmp_path, monkeypatch):
    """Review finding S7, kept on purpose and held here.

    The publish step writes the file under the database's write lock. That
    lock is what keeps a reconcile of another process from looking at a
    file that is half written, and it is given up by the operating system
    when the writer dies. Its price is this test: while the file is being
    written, every other writer of the same database waits, and one that
    waits longer than its busy timeout is refused, whatever it wanted to
    write. A reader is not held up, and sees the write as not yet settled.

    Whoever moves the write out of the lock changes this test, and has to
    say what then keeps a reconcile away from a write that is going on
    (ADR-0029, amendment of 2026-12-21).
    """
    root = make_checkout((tmp_path / "repo").resolve())
    db = tmp_path / "data" / "vanthor.db"
    store, assignment = approved_assignment(db, root)
    calls = Calls(store, assignment)
    another = Scope(user_id="local", workspace_id="another")
    on_disk, go_on = threading.Event(), threading.Event()
    write_file = files.write_file

    def held_up(*args, **kwargs):
        # The disk took its time after the bytes were there.
        write_file(*args, **kwargs)
        on_disk.set()
        assert go_on.wait(60)

    monkeypatch.setattr(files, "write_file", held_up)
    answers: list[dict] = []
    writer = threading.Thread(
        target=lambda: answers.append(
            calls("repo_write", path="src/a.py", content="a = 1\n", expected_sha256=ABSENT)
        )
    )
    writer.start()
    patient = threading.Thread(
        target=lambda: SQLiteSecurityStore(db, busy_timeout_seconds=60).append(
            FORGE_SCOPE, AuditEntry(type="test.waited", actor=FORGE_ACTOR, data={})
        )
    )
    try:
        assert on_disk.wait(60)
        assert (root / "src" / "a.py").read_bytes() == b"a = 1\n"

        # A reader gets in, and is shown the write as it is: begun, not settled.
        looking = SQLiteForgeStore(db, read_only=True)
        assert [
            (row.id, row.status) for row in looking.list_changes(FORGE_SCOPE, assignment.id)
        ] == [("src/a.py", "partial")]

        # A reconcile from elsewhere is the writer the lock is there for.
        # Let in now, it would judge a file that is being written: half
        # there, it would call the batch torn and block the assignment.
        # Whole, it would record the write itself, and the writer would be
        # told that it was superseded and had written nothing.
        elsewhere = SQLiteForgeStore(db, busy_timeout_seconds=0.2)
        with pytest.raises(StorageError, match="locked"):
            elsewhere.reconcile(
                FORGE_SCOPE,
                assignment.id,
                checkout=str(root),
                read=lambda name: files.read_file(root, name),
                actor=FORGE_ACTOR,
            )
        # And so is everybody else, in any workspace: that is the price.
        impatient = SQLiteSecurityStore(db, busy_timeout_seconds=0.2)
        with pytest.raises(StorageError, match="locked"):
            impatient.append(another, AuditEntry(type="test.refused", actor=FORGE_ACTOR, data={}))
        patient.start()
    finally:
        go_on.set()
        writer.join(60)
    patient.join(60)

    assert answers and answers[0].get("written") is True, answers
    changes = store.list_changes(FORGE_SCOPE, assignment.id)
    assert [(change.path, change.created) for change in changes] == [("src/a.py", True)]
    # The write ended whole: its row, and no intent left for anybody to resolve.
    with closing(sqlite3.connect(db)) as connection:
        open_intents = "SELECT * FROM forge_write_intents WHERE writes != '' OR batch_id != ''"
        assert connection.execute(open_intents).fetchall() == []
    log = SQLiteSecurityStore(db)
    assert not log.list_records(FORGE_SCOPE, limit=10, type_prefix="forge.batch.")
    # Who waited was served afterwards. Who gave up wrote nothing.
    assert [record.type for record in log.list_records(FORGE_SCOPE, limit=1)] == ["test.waited"]
    assert not log.list_records(another, limit=10)
