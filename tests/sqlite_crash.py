"""Helpers for the tests of a database a writer left unfinished (ADR-0024,
decision 63): a file with a hot rollback journal next to it, and a file in
write-ahead-log mode whose log was never checkpointed.

Neither starts a process or kills one. A second connection writes, and the
files are copied while its transaction is open: that is, byte for byte,
what a writer that lost power at that moment leaves on the disk.
"""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

_FILLER = "CREATE TABLE IF NOT EXISTS crash_filler (x TEXT)"


def journal_of(db: Path) -> Path:
    return db.with_name(db.name + "-journal")


def leave_hot_journal(db: Path) -> None:
    """Make ``db`` the file of a writer that stopped mid-write.

    A transaction too large for a one-page cache is spilled into the main
    file before it commits, with the old pages saved in the journal first.
    Both files are read at that moment and put back after the rollback. What
    is then on disk is a main file with half of a transaction in it and the
    journal that undoes it, held by nobody: a hot journal.
    """
    connection = sqlite3.connect(db, isolation_level=None)
    try:
        connection.execute(_FILLER)
        connection.executemany(
            "INSERT INTO crash_filler VALUES (?)", [("a" * 3000,) for _ in range(50)]
        )
        connection.execute("PRAGMA cache_size = 1")
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("UPDATE crash_filler SET x = ?", ("b" * 3000,))
        main, journal = db.read_bytes(), journal_of(db).read_bytes()
        connection.execute("ROLLBACK")
    finally:
        connection.close()
    assert main != db.read_bytes(), "the transaction was not spilled into the main file"
    db.write_bytes(main)
    journal_of(db).write_bytes(journal)


def leave_unfinished_wal(db: Path, crashed: Path, write: str) -> Path:
    """Copy ``db`` into the directory ``crashed`` as a writer in
    write-ahead-log mode left it when it died: the statement ``write`` is in
    the log and not in the main file. Returns the copy's path."""
    crashed.mkdir()
    connection = sqlite3.connect(db, isolation_level=None)
    try:
        assert connection.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
        connection.execute(write)
        for suffix in ("", "-wal", "-shm"):
            shutil.copy(db.with_name(db.name + suffix), crashed / (db.name + suffix))
    finally:
        connection.close()
    assert (crashed / (db.name + "-wal")).stat().st_size > 0
    return crashed / db.name
