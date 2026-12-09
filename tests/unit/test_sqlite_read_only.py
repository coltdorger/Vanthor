"""A database opened for reading only is opened so by SQLite itself
(ADR-0024, decision 63): ``mode=ro`` in a URI, with ``PRAGMA query_only``
on top. What the two commands of the operator view do with it is in
``tests/unit/test_status.py``. This is the database class and the two
functions that ask whether a file has a store's tables.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest

from tests.sqlite_crash import journal_of, leave_hot_journal, leave_unfinished_wal
from vanthor.core.errors import StorageError
from vanthor.memory import Scope
from vanthor.memory.sqlite import HOT_JOURNAL_MESSAGE, SQLiteDatabase, read_only_uri, recover
from vanthor.memory.sqlite_agents import SQLiteAgentStore, has_agent_tables
from vanthor.memory.sqlite_forge import SQLiteForgeStore, has_forge_tables
from vanthor.memory.sqlite_usage import read_report

SCOPE = Scope(user_id="local", workspace_id="alpha")


def files(directory: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(directory.iterdir())}


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "data" / "vanthor.db"
    SQLiteAgentStore(path)
    SQLiteForgeStore(path)
    return path


# ================================================================ the URI
def test_the_uri_of_a_path_keeps_what_a_uri_gives_a_meaning_to_as_part_of_the_name():
    assert read_only_uri(PurePosixPath("/data/vanthor.db")) == "file:///data/vanthor.db?mode=ro"
    assert (
        read_only_uri(PurePosixPath("/what? #3/100%41/ré/v.db?mode=rwc#x"))
        == "file:///what%3F%20%233/100%2541/r%C3%A9/v.db%3Fmode%3Drwc%23x?mode=ro"
    )


def test_a_windows_drive_is_written_the_way_sqlite_reads_one():
    assert (
        read_only_uri(PureWindowsPath(r"C:\Users\A Person\vanthor #1\vanthor.db"))
        == "file:///C:/Users/A%20Person/vanthor%20%231/vanthor.db?mode=ro"
    )
    assert read_only_uri(PureWindowsPath("d:/x/v.db")) == "file:///d:/x/v.db?mode=ro"


@pytest.mark.parametrize(
    "path", [r"\\box\share\data\vanthor.db", "//box/share/vanthor.db", r"\\?\C:\data\vanthor.db"]
)
def test_a_network_share_is_refused_in_words_and_not_handed_to_sqlite(path):
    """Its URI has the host where SQLite takes only nothing or
    ``localhost``. The spelling said to get around that can't be tested on
    anything this project runs on, so it is not guessed at."""
    with pytest.raises(StorageError) as refused:
        read_only_uri(PureWindowsPath(path), label="usage database")
    assert "the usage database at" in refused.value.message
    assert "is on a network share" in refused.value.message
    assert "map the share to a drive letter, or copy the file" in refused.value.message


def test_a_relative_path_is_opened_where_it_is(db, monkeypatch):
    monkeypatch.chdir(db.parent)
    with SQLiteDatabase(Path("vanthor.db"), read_only=True).transaction(write=False) as connection:
        assert connection.execute("SELECT count(*) FROM agents").fetchone() == (0,)
    assert has_agent_tables(Path("vanthor.db")) and has_forge_tables(Path("vanthor.db"))


# ================================================================ what it can't do
def test_a_read_only_connection_can_not_write_also_with_query_only_taken_off(db):
    """``query_only`` is a switch any statement on the connection can turn
    off. ``mode=ro`` is how the file was opened."""
    before = files(db.parent)
    database = SQLiteDatabase(db, read_only=True)
    with database.transaction(write=False) as connection:
        assert connection.execute("PRAGMA query_only").fetchone() == (1,)
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute("CREATE TABLE made_by_a_look (x)")
        connection.execute("PRAGMA query_only = OFF")
        for statement in (
            "CREATE TABLE made_by_a_look (x)",
            "DELETE FROM agents",
            "PRAGMA user_version = 99",
        ):
            with pytest.raises(sqlite3.OperationalError, match="readonly database"):
                connection.execute(statement)
    with pytest.raises(StorageError, match="opened for reading only"):
        database.transaction(write=True).__enter__()
    with pytest.raises(StorageError, match="opened for reading only"):
        database.prepare()
    assert files(db.parent) == before


def test_a_file_that_is_not_there_is_not_created_whoever_asks(tmp_path, monkeypatch):
    missing = tmp_path / "nowhere" / "vanthor.db"
    assert not has_agent_tables(missing) and not has_forge_tables(missing)
    with pytest.raises(StorageError, match="there is no session database"):
        SQLiteDatabase(missing, read_only=True).transaction(write=False).__enter__()
    # And when the file goes away after it was seen: the open itself can't
    # create one.
    here = tmp_path / "vanthor.db"
    monkeypatch.setattr(Path, "is_file", lambda self: True)
    for look in (has_agent_tables, has_forge_tables):
        with pytest.raises(StorageError, match="unable to open database file"):
            look(here)
    with pytest.raises(StorageError, match="unable to open database file"):
        read_report(here, SCOPE, by="day", since_day="2026-12-09")
    monkeypatch.undo()
    assert list(tmp_path.iterdir()) == []


# ================================================================ a writer that stopped
def test_asking_for_a_stores_tables_rolls_nothing_back(db):
    """The two questions every command asks first. Each opened the file
    read-write, so each played a hot journal back: a look that changed the
    database before the command had decided anything."""
    leave_hot_journal(db)
    before = files(db.parent)
    for look in (has_agent_tables, has_forge_tables):
        with pytest.raises(StorageError) as refused:
            look(db)
        assert HOT_JOURNAL_MESSAGE in refused.value.message
        assert "can't be read now" in refused.value.message
        assert files(db.parent) == before
    # Decision 29's reader, `vanthor usage`: the same path, the same answer.
    with pytest.raises(StorageError) as refused:
        read_report(db, SCOPE, by="day", since_day="2026-12-09")
    assert "the usage database at" in refused.value.message
    assert "a writer stopped mid-write" in refused.value.message
    assert files(db.parent) == before


def test_recover_plays_a_hot_journal_back_and_touches_nothing_else(db, tmp_path):
    clean = files(db.parent)
    recover(db)
    recover(tmp_path / "none.db")
    assert files(db.parent) == clean and not (tmp_path / "none.db").exists()

    leave_hot_journal(db)
    hot = db.read_bytes()
    recover(db)
    assert not journal_of(db).exists() and db.read_bytes() != hot
    assert has_agent_tables(db) and has_forge_tables(db)
    with SQLiteDatabase(db, read_only=True).transaction(write=False) as connection:
        # What the writer had not committed is gone: every row is as it was.
        assert connection.execute(
            "SELECT count(*), min(x), max(x) FROM crash_filler"
        ).fetchone() == (50, "a" * 3000, "a" * 3000)
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_recover_leaves_the_journal_of_a_writer_that_is_still_at_work(db):
    writer = sqlite3.connect(db, isolation_level=None)
    try:
        writer.execute("CREATE TABLE at_work (x)")
        writer.execute("BEGIN IMMEDIATE")
        writer.executemany("INSERT INTO at_work VALUES (?)", [("a" * 3000,) for _ in range(50)])
        # Its journal is there, and it holds the lock that says "not hot".
        assert journal_of(db).is_file()
        journal = journal_of(db).read_bytes()
        recover(db)
        assert journal_of(db).read_bytes() == journal
        # And a look beside a writer reads what was committed.
        assert has_agent_tables(db)
        writer.execute("COMMIT")
        assert writer.execute("SELECT count(*) FROM at_work").fetchone() == (50,)
    finally:
        writer.close()


def test_asking_for_a_stores_tables_checkpoints_no_write_ahead_log(db, tmp_path):
    crashed = leave_unfinished_wal(db, tmp_path / "crashed", "CREATE TABLE only_in_the_log (x)")
    before = files(crashed.parent)
    assert has_agent_tables(crashed) and has_forge_tables(crashed)
    assert read_report(crashed, SCOPE, by="day", since_day="2026-12-09") == ()
    after = files(crashed.parent)
    assert set(after) == set(before)
    assert after[crashed.name] == before[crashed.name]
    assert after[crashed.name + "-wal"] == before[crashed.name + "-wal"]
