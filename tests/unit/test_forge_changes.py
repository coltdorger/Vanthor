"""Forge, slice 2 (ADR-0022, section 16): the change set, the file tools as
a model would use them, and the diff the harness builds.

Every store has its clock handed to it. The checkouts are directories of
plain files (``tests/forge_helpers.py``): no test runs git, nothing sleeps
and nothing reads the time of day. What a tool must *refuse* is in
``tests/security/test_forge_paths.py``.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from tests.forge_helpers import (
    COMMIT,
    FORGE_KEY,
    FORGE_SCOPE,
    LINKS,
    WINDOWS,
    Calls,
    approved_assignment,
    before_review,
    lease_of,
    make_checkout,
    refused,
)
from vanthor.core.errors import StorageError
from vanthor.forge import files
from vanthor.forge.changeset import assemble, patch_hash
from vanthor.forge.diff import file_diff, patch
from vanthor.memory import Scope, SQLiteSecurityStore
from vanthor.memory.audit import FORGE_FILE_WRITTEN, FORGE_PATCH_EXPORTED, FORGE_REFUSED
from vanthor.memory.forge import (
    ABSENT,
    MAX_WRITES,
    WRITABLE_STATES,
    Approval,
    Change,
    FileRefused,
    InvalidRow,
    PendingWrite,
)
from vanthor.memory.knowledge import content_hash
from vanthor.memory.sqlite import LATEST_VERSION, MIGRATIONS
from vanthor.memory.sqlite_agents import CHANGES_VERSION, READABLE_VERSIONS
from vanthor.memory.sqlite_forge import SQLiteForgeStore, path_hmac

CALC = "def sub(a, b):\n    return a - b\n"
ADDED = "def add(a, b):\n    return a + b\n\n\n" + CALC


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "data" / "vanthor.db"


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    root = make_checkout((tmp_path / "forge-checkout").resolve())
    (root / "src").mkdir()
    (root / "src" / "calc.py").write_text(CALC, encoding="utf-8", newline="\n")
    return root


@pytest.fixture
def approved(db: Path, checkout: Path):
    return approved_assignment(db, checkout)


@pytest.fixture
def calls(approved) -> Calls:
    store, assignment = approved
    return Calls(store, assignment)


def records(db: Path, prefix: str = "forge.") -> list[tuple[str, dict]]:
    found = SQLiteSecurityStore(db).list_records(FORGE_SCOPE, limit=1000, type_prefix=prefix)
    return [(record.type, record.data) for record in sorted(found, key=lambda r: r.sequence)]


def raw(db: Path, sql: str, *params: object) -> list[tuple]:
    connection = sqlite3.connect(db)
    try:
        rows = connection.execute(sql, params).fetchall()
        connection.commit()
        return rows
    finally:
        connection.close()


def write(calls: Calls, path: str, text: str, before: str | None = None) -> dict:
    expected = ABSENT if before is None else content_hash(before)
    return calls("repo_write", path=path, expected_sha256=expected, content=text)


# ================================================================ reading
def test_a_file_is_read_with_the_hash_of_all_of_it(calls, checkout):
    result = calls("repo_read", path="src/calc.py")
    assert result == {
        "path": "src/calc.py",
        "sha256": hashlib.sha256(CALC.encode()).hexdigest(),
        "bytes": len(CALC),
        "lines": 2,
        "start_line": 1,
        "end_line": 2,
        "more": False,
        "line_cut": False,
        "ends_with_newline": True,
        "text": "def sub(a, b):\n    return a - b",
    }
    part = calls("repo_read", path="src/calc.py", start_line=2, max_lines=1)
    assert part["text"] == "    return a - b" and part["sha256"] == result["sha256"]
    assert (part["start_line"], part["end_line"], part["more"]) == (2, 2, False)
    first = calls("repo_read", path="src/calc.py", max_lines=1)
    assert first["text"] == "def sub(a, b):" and first["more"] is True
    assert "there is no line 3" in refused(calls("repo_read", path="src/calc.py", start_line=3))
    for bad in ({"start_line": 0}, {"max_lines": 0}, {"max_lines": 2001}, {"lines": 3}):
        assert calls("repo_read", path="src/calc.py", **bad)["error"]["code"] == "invalid_arguments"
    (checkout / "src" / "empty.py").write_text("", encoding="utf-8", newline="\n")
    empty = calls("repo_read", path="src/empty.py")
    assert (empty["lines"], empty["text"], empty["end_line"], empty["more"]) == (0, "", 0, False)
    (checkout / "src" / "nonl.py").write_text("one\ntwo", encoding="utf-8", newline="\n")
    assert calls("repo_read", path="src/nonl.py")["ends_with_newline"] is False
    (checkout / "src" / "binary.py").write_bytes(b"\xff\xfe\x00")
    assert refused(calls("repo_read", path="src/binary.py")) == "that file is not UTF-8 text"


def test_a_long_file_is_read_in_parts_that_fit_a_result(calls, checkout):
    lines = [f"line {number} " + '\U0001f600 é "quoted" \\ ' * 3 for number in range(900)]
    text = "\n".join(lines) + "\n"
    (checkout / "src" / "long.py").write_text(text, encoding="utf-8", newline="\n")
    got: list[str] = []
    start = 1
    for _turn in range(200):
        part = calls("repo_read", path="src/long.py", start_line=start, max_lines=2000)
        # What the registry would cut at 16,000 characters is never reached.
        assert len(json.dumps(part, sort_keys=True)) < 16_000 and "truncated" not in part
        got += part["text"].split("\n")
        assert part["sha256"] == content_hash(text) and part["lines"] == 900
        if not part["more"]:
            break
        start = part["end_line"] + 1
    assert got == lines
    # One line longer than a result: its start, and the result says so.
    (checkout / "src" / "wide.py").write_text(
        "x" * 50_000 + "\nnext\n", encoding="utf-8", newline="\n"
    )
    wide = calls("repo_read", path="src/wide.py")
    assert wide["line_cut"] is True and wide["text"] == "x" * 1000
    assert (wide["end_line"], wide["more"]) == (1, True)
    assert calls("repo_read", path="src/wide.py", start_line=2)["text"] == "next"


def test_a_search_finds_a_literal_text_in_a_file_or_under_a_directory(calls, checkout):
    (checkout / "src" / "deep").mkdir()
    (checkout / "src" / "deep" / "more.py").write_text(
        "x = sub(1, 2)\n# a.b\n", encoding="utf-8", newline="\n"
    )
    (checkout / "src" / "blob.py").write_bytes(b"sub \xff")
    found = calls("repo_search", text="sub(")
    assert found["matches"] == [
        {"path": "src/calc.py", "line": 1, "text": "def sub(a, b):"},
        {"path": "src/deep/more.py", "line": 1, "text": "x = sub(1, 2)"},
    ]
    assert (found["files_searched"], found["not_searched"], found["complete"]) == (3, 1, True)
    one = calls("repo_search", text="sub", path="src/deep/more.py")
    assert [match["path"] for match in one["matches"]] == ["src/deep/more.py"]
    assert one["files_searched"] == 1
    under = calls("repo_search", text="sub", path="src/deep")
    assert [match["path"] for match in under["matches"]] == ["src/deep/more.py"]
    # Case matters, and a dot is a dot.
    assert calls("repo_search", text="SUB")["matches"] == []
    assert [m["line"] for m in calls("repo_search", text="a.b")["matches"]] == [2]
    assert (
        refused(calls("repo_search", text="x", path="src/nothing")) == "there is no such directory"
    )
    (checkout / "src" / "wide.py").write_text(
        "needle " + "y" * 900 + "\n", encoding="utf-8", newline="\n"
    )
    assert len(calls("repo_search", text="needle")["matches"][0]["text"]) == 200


def test_a_listing_names_files_and_directories(calls, checkout):
    (checkout / "src" / "deep").mkdir()
    assert calls("repo_list") == {
        "path": "",
        "entries": [{"name": "src", "kind": "dir"}],
        "not_shown": 0,
        "complete": True,
    }
    assert calls("repo_list", path="src")["entries"] == [
        {"name": "calc.py", "kind": "file"},
        {"name": "deep", "kind": "dir"},
    ]
    assert refused(calls("repo_list", path="nothing")) == "there is no such directory"


# ================================================================ writing
def test_a_write_is_a_row_with_both_hashes_and_its_audit_record(calls, approved, checkout, db):
    store, assignment = approved
    result = write(calls, "src/calc.py", ADDED, CALC)
    assert result == {
        "written": True,
        "path": "src/calc.py",
        "created": False,
        "sha256": content_hash(ADDED),
        "bytes": len(ADDED),
        "files_changed": 1,
        "bytes_in_all": len(ADDED),
    }
    assert (checkout / "src" / "calc.py").read_text(encoding="utf-8") == ADDED
    created = write(calls, "src/pkg/deep/new.py", "X = 1\n")
    assert created["created"] is True and created["files_changed"] == 2
    assert (checkout / "src" / "pkg" / "deep" / "new.py").read_text(encoding="utf-8") == "X = 1\n"
    again = write(calls, "src/calc.py", CALC + "# done\n", ADDED)
    assert again["files_changed"] == 2
    rows = store.list_changes(FORGE_SCOPE, assignment.id)
    assert all(isinstance(row, Change) for row in rows)
    assert [
        (row.seq, row.path, row.before_sha256, row.after_sha256, row.after_bytes, row.original)
        for row in rows
    ] == [
        (1, "src/calc.py", content_hash(CALC), content_hash(ADDED), len(ADDED), CALC),
        (2, "src/pkg/deep/new.py", ABSENT, content_hash("X = 1\n"), 6, None),
        # The text before is kept once, with the path's first row.
        (3, "src/calc.py", content_hash(ADDED), content_hash(CALC + "# done\n"), 39, None),
    ]
    assert {(row.task_id, row.execution_id) for row in rows} == {(calls.task_id, "exec-1")}
    assert [row.created for row in rows] == [False, True, False]
    assert rows[0].created_at < rows[1].created_at < rows[2].created_at
    assert rows[0].created_at.tzinfo is not None and rows[0].created_at.year == 2026
    written = [data for kind, data in records(db) if kind == FORGE_FILE_WRITTEN]
    assert written == [
        {
            "assignment": assignment.id,
            "repo": "sandbox",
            "seq": 1,
            "created": False,
            "bytes": len(ADDED),
            "files": 1,
            "total_bytes": len(ADDED),
            "before_sha256": content_hash(CALC),
            "after_sha256": content_hash(ADDED),
            "task": calls.task_id,
            "path_hmac_sha256": path_hmac(FORGE_KEY, "src/calc.py"),
        },
        {
            "assignment": assignment.id,
            "repo": "sandbox",
            "seq": 2,
            "created": True,
            "bytes": 6,
            "files": 2,
            "total_bytes": len(ADDED) + 6,
            "before_sha256": ABSENT,
            "after_sha256": content_hash("X = 1\n"),
            "task": calls.task_id,
            "path_hmac_sha256": path_hmac(FORGE_KEY, "src/pkg/deep/new.py"),
        },
        {
            "assignment": assignment.id,
            "repo": "sandbox",
            "seq": 3,
            "created": False,
            "bytes": 39,
            "files": 2,
            "total_bytes": 45,
            "before_sha256": content_hash(ADDED),
            "after_sha256": content_hash(CALC + "# done\n"),
            "task": calls.task_id,
            "path_hmac_sha256": path_hmac(FORGE_KEY, "src/calc.py"),
        },
    ]
    # The log holds no path and no text of a file.
    log = json.dumps(records(db))
    for text in ("calc", "src/", "pkg", "def sub", "X = 1"):
        assert text not in log
    stored = SQLiteSecurityStore(db).list_records(FORGE_SCOPE, limit=10, type_prefix="forge.file")
    assert {(record.actor, record.execution_id) for record in stored} == {("forge", "exec-1")}
    assert SQLiteSecurityStore(db).verify(FORGE_SCOPE).ok


def test_one_passage_is_replaced_when_it_occurs_exactly_once(calls, checkout):
    result = calls(
        "repo_write",
        path="src/calc.py",
        expected_sha256=content_hash(CALC),
        old_text="def sub",
        new_text="def add(a, b):\n    return a + b\n\n\ndef sub",
    )
    assert result["written"] and result["sha256"] == content_hash(ADDED)
    assert (checkout / "src" / "calc.py").read_text(encoding="utf-8") == ADDED
    for old, times in (("return", 2), ("nothing like it", 0)):
        again = calls(
            "repo_write",
            path="src/calc.py",
            expected_sha256=content_hash(ADDED),
            old_text=old,
            new_text="a + b",
        )
        assert f"old_text occurs {times} time(s)" in refused(again)
    # The same text again changes nothing, and says so.
    same = calls(
        "repo_write", path="src/calc.py", expected_sha256=content_hash(ADDED), content=ADDED
    )
    assert refused(same) == "nothing was written: the file already holds that text"
    missing = calls(
        "repo_write", path="src/new.py", expected_sha256=ABSENT, old_text="a", new_text="b"
    )
    assert "old_text occurs 0 time(s)" in refused(missing)
    assert (checkout / "src" / "calc.py").read_text(encoding="utf-8") == ADDED
    for arguments in (
        {"content": "x", "old_text": "a", "new_text": "b"},
        {"old_text": "a"},
        {"new_text": "b"},
        {},
        {"old_text": "a", "new_text": "a"},
        {"old_text": "", "new_text": "a"},
    ):
        bad = calls("repo_write", path="src/calc.py", expected_sha256=ABSENT, **arguments)
        assert bad["error"]["code"] == "invalid_arguments", arguments
    for expected in ("", "ABSENT", "0" * 63, "g" * 64, "0" * 65, "absent "):
        bad = calls("repo_write", path="src/calc.py", expected_sha256=expected, content="x")
        assert bad["error"]["code"] == "invalid_arguments", expected


def test_a_write_carries_the_hash_of_what_was_read_and_is_refused_on_any_other(
    calls, approved, checkout, db
):
    store, assignment = approved
    for expected in (ABSENT, "0" * 64, content_hash(ADDED)):
        result = calls("repo_write", path="src/calc.py", expected_sha256=expected, content="x\n")
        assert "the file is not what expected_sha256 says" in refused(result)
    result = calls(
        "repo_write", path="src/new.py", expected_sha256=content_hash("x"), content="x\n"
    )
    assert "there is no such file" in refused(result)
    assert (checkout / "src" / "calc.py").read_text(encoding="utf-8") == CALC
    assert not (checkout / "src" / "new.py").exists()
    assert store.list_changes(FORGE_SCOPE, assignment.id) == ()
    assert [data["reason"] for _kind, data in records(db, FORGE_REFUSED)] == ["hash_mismatch"] * 4
    # The hash a model is handed by repo_read is the one that writes.
    assert calls(
        "repo_write",
        path="src/calc.py",
        expected_sha256=calls.read_hash("src/calc.py"),
        content=ADDED,
    )["written"]


def test_a_file_changed_outside_the_change_set_is_not_written_again(calls, approved, checkout, db):
    """The store's half of the hash: what a path's last row left must be
    what the file is, even when the model read the file as it is now."""
    store, assignment = approved
    assert write(calls, "src/calc.py", ADDED, CALC)["written"]
    (checkout / "src" / "calc.py").write_text("# edited by hand\n", encoding="utf-8", newline="\n")
    result = calls(
        "repo_write",
        path="src/calc.py",
        expected_sha256=calls.read_hash("src/calc.py"),
        content="x = 1\n",
    )
    assert "not as this assignment's last write left it" in refused(result)
    assert (checkout / "src" / "calc.py").read_text(encoding="utf-8") == "# edited by hand\n"
    assert len(store.list_changes(FORGE_SCOPE, assignment.id)) == 1
    assert records(db, FORGE_REFUSED)[-1][1] == {
        "assignment": assignment.id,
        "what": "repo_write",
        "reason": "hash_mismatch",
        "task": calls.task_id,
    }
    # Another file is written as before.
    assert write(calls, "src/other.py", "x = 1\n")["written"]


class Meddling:
    """A store that lets something else touch the checkout between the
    tool's look at a file and the write: the moment a check can't cover."""

    def __init__(self, store: SQLiteForgeStore, meddle) -> None:
        self._store, self._meddle = store, meddle
        self.path = store.path

    def record_write(self, scope, assignment_id, pending, *, apply, read):
        self._meddle()
        return self._store.record_write(scope, assignment_id, pending, apply=apply, read=read)

    def record_tool_refusal(self, *args, **kwargs):
        return self._store.record_tool_refusal(*args, **kwargs)

    # What the tools ask before a call, and what the helper asks to find
    # the run they are for: passed on unchanged.
    def why_not_open(self, *args, **kwargs):
        return self._store.why_not_open(*args, **kwargs)

    def get_stage(self, *args, **kwargs):
        return self._store.get_stage(*args, **kwargs)


def test_a_file_that_changes_between_the_look_and_the_write_is_not_written(approved, checkout, db):
    store, assignment = approved
    target = checkout / "src" / "calc.py"
    calls = Calls(
        Meddling(store, lambda: target.write_text("# raced\n", encoding="utf-8", newline="\n")),
        assignment,
    )  # type: ignore[arg-type]
    result = write(calls, "src/calc.py", ADDED, CALC)
    assert "not what it was a moment ago" in refused(result)
    assert target.read_text(encoding="utf-8") == "# raced\n"
    # A file that appears where one is being created is not overwritten.
    new = checkout / "src" / "new.py"
    calls = Calls(
        Meddling(store, lambda: new.write_text("# raced\n", encoding="utf-8", newline="\n")),
        assignment,
    )  # type: ignore[arg-type]
    assert "not what it was a moment ago" in refused(write(calls, "src/new.py", "x = 1\n"))
    assert new.read_text(encoding="utf-8") == "# raced\n"
    # And one that is gone is not made again in the place of a replacement.
    calls = Calls(Meddling(store, new.unlink), assignment)  # type: ignore[arg-type]
    assert refused(write(calls, "src/new.py", "x = 1\n", "# raced\n"))
    assert not new.exists()
    # No row, no record of a write, and each refusal in the log.
    assert store.list_changes(FORGE_SCOPE, assignment.id) == ()
    assert [kind for kind, _data in records(db) if kind == FORGE_FILE_WRITTEN] == []
    assert [data["reason"] for _kind, data in records(db, FORGE_REFUSED)] == ["hash_mismatch"] * 3
    assert SQLiteSecurityStore(db).verify(FORGE_SCOPE).ok


def test_failed_file_flush_cannot_commit_a_successful_write(
    calls, approved, checkout, db, monkeypatch
):
    store, assignment = approved
    sync = os.fsync
    attempts = []

    def fail_once(fd):
        attempts.append(os.fstat(fd).st_size)
        if len(attempts) == 1:
            raise OSError(5, "I/O")
        sync(fd)

    monkeypatch.setattr(files.os, "fsync", fail_once)
    assert refused(write(calls, "src/calc.py", ADDED, CALC))
    assert attempts == [len(ADDED), len(CALC)]
    assert (checkout / "src/calc.py").read_bytes() == CALC.encode()
    assert store.list_changes(FORGE_SCOPE, assignment.id) == ()
    assert not records(db, FORGE_FILE_WRITTEN)


def test_a_write_that_fails_halfway_is_put_back_and_leaves_no_row(
    calls, approved, checkout, db, monkeypatch
):
    store, assignment = approved
    honest = files._write_all
    attempts: list[int] = []

    def failing(descriptor: int, data: bytes) -> None:
        attempts.append(len(data))
        if len(attempts) == 1:
            os.write(descriptor, data[:5])
            raise OSError(28, "No space left on device")
        honest(descriptor, data)

    monkeypatch.setattr(files, "_write_all", failing)
    result = write(calls, "src/calc.py", ADDED, CALC)
    assert refused(result) == "nothing was written: the file could not be written"
    assert attempts == [len(ADDED), len(CALC)]
    assert (checkout / "src" / "calc.py").read_text(encoding="utf-8") == CALC
    assert store.list_changes(FORGE_SCOPE, assignment.id) == ()
    assert [(kind, data["reason"]) for kind, data in records(db)[-1:]] == [
        (FORGE_REFUSED, "write_failed")
    ]
    assert FORGE_FILE_WRITTEN not in [kind for kind, _data in records(db)]
    # An unsuccessful restoration leaves an explicit, blocking marker.
    monkeypatch.setattr(files, "_write_all", lambda *_: (_ for _ in ()).throw(OSError(5, "I/O")))
    assert "partial" in refused(write(calls, "src/calc.py", ADDED, CALC))
    assert "partial" in refused(write(calls, "src/brand-new.py", "x\n"))
    assert not (checkout / "src/brand-new.py").exists()
    (marker,) = store.list_changes(FORGE_SCOPE, assignment.id)
    assert marker.status == "partial"
    assert FORGE_FILE_WRITTEN not in [kind for kind, _data in records(db)]


def test_a_row_is_never_written_without_its_audit_record(
    calls, approved, checkout, db, monkeypatch
):
    _store, assignment = approved
    from vanthor.memory import sqlite_forge

    honest = sqlite_forge.append_record

    def failing(connection, scope, entry, now):
        if entry.type == FORGE_FILE_WRITTEN:
            raise StorageError("the audit log could not be written")
        return honest(connection, scope, entry, now)

    monkeypatch.setattr(sqlite_forge, "append_record", failing)
    result = write(calls, "src/calc.py", ADDED, CALC)
    assert refused(result) == "nothing was written: the write could not be recorded"
    # The row is undone, and the file was never touched: it is written last.
    assert raw(db, "SELECT COUNT(*) FROM forge_changes") == [(0,)]
    assert (checkout / "src" / "calc.py").read_text(encoding="utf-8") == CALC
    assert records(db)[-1] == (
        FORGE_REFUSED,
        {
            "assignment": assignment.id,
            "what": "repo_write",
            "reason": "failed",
            "task": calls.task_id,
        },
    )
    # A store that fails as a whole is said as that, and not as a write.
    monkeypatch.setattr(
        SQLiteForgeStore,
        "record_write",
        lambda *_a, **_k: (_ for _ in ()).throw(StorageError("database is locked")),
    )
    assert "could not be recorded" in refused(write(calls, "src/calc.py", ADDED, CALC))


def test_only_text_a_terminal_draws_is_written(calls, checkout, db):
    for bad in (
        "x = 1\x1b[2J\n",
        "x = 1\r\n",
        "x = '‮'\n",
        "x = 1​\n",
        "x\x00y\n",
        "x = 1\x0c\n",
        "﻿x = 1\n",
    ):
        result = write(calls, "src/new.py", bad)
        assert "characters a terminal does not draw" in refused(result), repr(bad)
        assert not (checkout / "src" / "new.py").exists()
    # A passage in a file that holds such a character elsewhere: refused whole.
    (checkout / "src" / "old.py").write_bytes(b"a = 1\r\nb = 2\r\n")
    result = calls(
        "repo_write",
        path="src/old.py",
        expected_sha256=calls.read_hash("src/old.py"),
        old_text="b = 2",
        new_text="b = 3",
    )
    assert "characters a terminal does not draw" in refused(result)
    assert (checkout / "src" / "old.py").read_bytes() == b"a = 1\r\nb = 2\r\n"
    # It can be replaced whole, by text that is drawn.
    assert write(calls, "src/old.py", "a = 1\nb = 3\n", "a = 1\r\nb = 2\r\n")["written"]
    (checkout / "src" / "blob.py").write_bytes(b"\xff\xfe")
    result = calls(
        "repo_write",
        path="src/blob.py",
        expected_sha256=hashlib.sha256(b"\xff\xfe").hexdigest(),
        content="x = 1\n",
    )
    assert "not UTF-8 text" in refused(result)
    assert (checkout / "src" / "blob.py").read_bytes() == b"\xff\xfe"
    # None of these is a refusal of the confinement: none is in the log.
    assert records(db, FORGE_REFUSED) == []
    assert write(calls, "src/new.py", "café = '✓'\n\ttab\n")["written"]


def test_a_write_keeps_the_files_mode_and_names_no_other_file(calls, checkout):
    target = checkout / "src" / "calc.py"
    if not WINDOWS:
        target.chmod(0o755)
    inode = target.stat().st_ino
    assert write(calls, "src/calc.py", ADDED, CALC)["written"]
    # The same file, written in place: not a new one under the old name.
    assert target.stat().st_ino == inode
    assert write(calls, "src/new.py", "x = 1\n")["written"]
    if not WINDOWS:
        # Windows keeps no POSIX mode: there is nothing to keep or to give.
        assert stat.S_IMODE(target.stat().st_mode) == 0o755
        assert stat.S_IMODE((checkout / "src" / "new.py").stat().st_mode) & 0o133 == 0
    assert sorted(path.name for path in (checkout / "src").iterdir()) == ["calc.py", "new.py"]


def test_nothing_is_written_for_an_assignment_that_was_cancelled(calls, approved, checkout, db):
    store, assignment = approved
    assert frozenset({"working"}) == WRITABLE_STATES
    assert write(calls, "src/calc.py", ADDED, CALC)["written"]
    store.cancel(FORGE_SCOPE, assignment.id, actor="os:test")
    result = write(calls, "src/calc.py", CALC, ADDED)
    assert "is cancelled: nothing is written for it" in refused(result)
    assert (checkout / "src" / "calc.py").read_text(encoding="utf-8") == ADDED
    assert records(db)[-1][1]["reason"] == "state"
    # What it wrote before can still be looked at.
    assert len(store.list_changes(FORGE_SCOPE, assignment.id)) == 1


def _pending(root: Path, **changes: object) -> PendingWrite:
    values: dict[str, object] = {
        "checkout": str(root),
        "path": "src/x.py",
        "before_sha256": ABSENT,
        "after_sha256": content_hash("x"),
        "after_bytes": 1,
    }
    values.update(changes)
    return PendingWrite(**values)  # type: ignore[arg-type]


def test_the_store_checks_a_write_itself_whatever_the_tool_checked(approved, checkout, db):
    store, assignment = approved
    applied: list[str] = []

    def apply() -> None:
        applied.append("written")

    # Slice 3's review (L1): a write is the stage's own task's, under the
    # lease of the run that holds it. The store is asked as that run.
    stage = store.get_stage(FORGE_SCOPE, assignment.id, "working")
    assert stage is not None
    mine = {"task_id": stage.task_id, "lease_token": lease_of(db, stage.task_id)}

    def answer(**changes: object):
        return store.record_write(
            FORGE_SCOPE,
            assignment.id,
            _pending(checkout, **{**mine, **changes}),
            apply=apply,
            read=lambda _: b"x" * 200_000,
        )

    # Not the stage's task, or not under its lease: nothing is written.
    assert answer(task_id="task-of-nobody").reason == "state"
    assert answer(lease_token="x" * 32).reason == "state"
    assert answer(lease_token="").reason == "state"
    assert applied == []

    assert answer(path="docs/x.md").reason == "not_writable"
    assert answer(path="tests/security/x.py").reason == "protected"
    assert answer(path="src/.env").reason == "unreadable"
    assert answer(checkout="/srv/another").reason == "state"
    assert answer(
        after_bytes=200_000, after_sha256=content_hash("x" * 200_000)
    ).accepted is True and applied == ["written"]
    # A second first write of a path the change set already has.
    assert answer().reason == "hash_mismatch"
    with pytest.raises(StorageError, match="there is no assignment"):
        store.record_write(
            FORGE_SCOPE, "fa_ffffffffffff", _pending(checkout), apply=apply, read=lambda _: None
        )
    with pytest.raises(StorageError, match="there is no assignment"):
        store.record_write(
            FORGE_SCOPE, "not an id", _pending(checkout), apply=apply, read=lambda _: None
        )
    other = Scope(user_id="local", workspace_id="beta")
    with pytest.raises(StorageError, match="there is no assignment"):
        store.record_write(
            other, assignment.id, _pending(checkout), apply=apply, read=lambda _: None
        )
    assert applied == ["written"]
    # What a write can't be at all is refused before the store is asked.
    for bad in (
        {"before_sha256": "x"},
        {"after_sha256": ABSENT},
        {"after_bytes": 200_001},
        {"after_bytes": -1},
        {"before_text": "was there"},
        {"before_sha256": content_hash("a")},
        {"before_sha256": content_hash("a"), "before_text": "b"},
        {"before_sha256": content_hash("x"), "before_text": "x"},
        {"path": "../x"},
        {"path": "/etc/passwd"},
        {"checkout": ""},
    ):
        with pytest.raises(ValidationError):
            _pending(checkout, **bad)
    # An apply that fails in a way nobody planned for is still a refusal.
    result = store.record_write(
        FORGE_SCOPE,
        assignment.id,
        _pending(checkout, path="src/y.py", **mine),
        read=lambda _: None,
        apply=lambda: (_ for _ in ()).throw(PermissionError(13, "denied")),
    )
    assert (result.accepted, result.reason) == (False, "write_failed")
    result = store.record_write(
        FORGE_SCOPE,
        assignment.id,
        _pending(checkout, path="src/y.py", **mine),
        read=lambda _: None,
        apply=lambda: (_ for _ in ()).throw(FileRefused("link", "a link")),
    )
    assert (result.accepted, result.reason, result.message) == (False, "link", "a link")
    assert len(store.list_changes(FORGE_SCOPE, assignment.id)) == 1


def test_a_refusal_record_holds_only_words_from_fixed_sets(approved, db):
    store, assignment = approved
    store.record_tool_refusal(FORGE_SCOPE, assignment.id, tool="repo_read", reason="git")
    store.record_tool_refusal(
        FORGE_SCOPE,
        assignment.id,
        tool="repo_write",
        reason="bound",
        task_id="task 9; rm",
        execution_id="exec-9",
    )
    # None of these is recorded.
    store.record_tool_refusal(FORGE_SCOPE, assignment.id, tool="rm -rf", reason="git")
    store.record_tool_refusal(FORGE_SCOPE, assignment.id, tool="repo_read", reason="because")  # type: ignore[arg-type]
    store.record_tool_refusal(FORGE_SCOPE, "fa_ffffffffffff", tool="repo_read", reason="git")
    store.record_tool_refusal(FORGE_SCOPE, "nothing", tool="repo_read", reason="git")
    assert records(db, FORGE_REFUSED) == [
        (FORGE_REFUSED, {"assignment": assignment.id, "what": "repo_read", "reason": "git"}),
        (FORGE_REFUSED, {"assignment": assignment.id, "what": "repo_write", "reason": "bound"}),
    ]
    reading = SQLiteForgeStore(db, read_only=True)
    with pytest.raises(StorageError, match="reading only"):
        reading.record_tool_refusal(FORGE_SCOPE, assignment.id, tool="repo_read", reason="git")
    # A tool whose record can't be written still refuses.
    calls = Calls(reading, assignment)
    assert refused(calls("repo_read", path=".git/HEAD"))
    assert refused(calls("repo_write", path="src/x.py", expected_sha256=ABSENT, content="x"))


# ================================================================ one bad row
def test_one_row_that_can_not_be_read_is_one_row_and_stops_only_its_assignment(
    calls, approved, checkout, db, tmp_path
):
    store, assignment = approved
    assert write(calls, "src/calc.py", ADDED, CALC)["written"]
    other_root = make_checkout((tmp_path / "second").resolve())
    (other_root / "src").mkdir()
    _store, other = approved_assignment(db, other_root, name="second")
    others = Calls(store, other)
    for number, (column, value) in enumerate(
        (
            ("path", "CAST(x'ff2e7079' AS TEXT)"),
            ("path", "'../../etc/passwd'"),
            ("path", "'.git/config'"),
            ("after_sha256", "'not a hash'"),
            ("after_bytes", "'many'"),
            ("created_at", "'yesterday'"),
            ("before_sha256", "CAST(x'ff' AS TEXT)"),
        ),
        start=2,
    ):
        cells = {
            "path": "'src/ok.py'",
            "before_sha256": "'absent'",
            "after_sha256": f"'{'1' * 64}'",
            "after_bytes": "1",
            "created_at": "'2026-11-26T12:00:00+00:00'",
        } | {column: value}
        raw(
            db,
            "INSERT INTO forge_changes (user_id, workspace_id, assignment_id, seq, path, "  # noqa: S608
            "before_sha256, after_sha256, after_bytes, created_at) VALUES "
            f"('local', 'alpha', ?, ?, {cells['path']}, {cells['before_sha256']}, "
            f"{cells['after_sha256']}, {cells['after_bytes']}, {cells['created_at']})",
            assignment.id,
            number,
        )
    rows = store.list_changes(FORGE_SCOPE, assignment.id)
    assert isinstance(rows[0], Change) and rows[0].path == "src/calc.py"
    assert [type(row) for row in rows[1:]] == [InvalidRow] * 7
    assert [row.id for row in rows[1:]] == ["2", "3", "4", "5", "6", "7", "8"]
    view = assemble(rows, assignment.approval)
    assert view.invalid_rows == 7 and [file.path for file in view.files] == ["src/calc.py"]
    assert view.problems == ("7 row(s) of the change set can't be read",)
    # Its own writes stop: the bounds can't be worked out from such rows.
    result = write(calls, "src/more.py", "x = 1\n")
    assert "has a row that can't be read" in refused(result)
    assert not (checkout / "src" / "more.py").exists()
    assert records(db, FORGE_REFUSED)[-1][1]["reason"] == "invalid"
    # Nothing else does.
    assert write(others, "src/more.py", "x = 1\n")["written"]
    assert len(store.list_changes(FORGE_SCOPE, other.id)) == 1
    assert calls("repo_read", path="src/calc.py")["text"].startswith("def add")
    assert store.get_assignment(FORGE_SCOPE, assignment.id) is not None
    assert len(store.list_assignments(FORGE_SCOPE)) == 2


# ================================================================ the schema
def test_migration_16_adds_one_table_and_changes_none():
    migration = next(migration for migration in MIGRATIONS if migration.version == 16)
    assert CHANGES_VERSION == 16 < LATEST_VERSION
    statements = [" ".join(statement.split()) for statement in migration.statements]
    assert [s.split("(")[0].strip() for s in statements] == [
        "CREATE TABLE forge_changes",
        "PRAGMA user_version = 16",
    ]
    assert "PRIMARY KEY (user_id, workspace_id, assignment_id, seq)" in statements[0]


def test_a_row_of_the_change_set_is_inserted_and_never_changed():
    from vanthor.memory import sqlite_forge

    statements = {
        name: " ".join(value.split())
        for name, value in vars(sqlite_forge).items()
        if name.startswith("_SQL_") and not name.endswith("_COLUMNS")
    }
    about = {name: sql for name, sql in statements.items() if "forge_changes" in sql}
    # (`_SQL_TASK_WROTE`, slice 6, counts the rows one task wrote: a read.)
    assert sorted(about) == [
        "_SQL_CHANGE_SIZES",
        "_SQL_INSERT_CHANGE",
        "_SQL_LIST_CHANGES",
        "_SQL_TASK_WROTE",
    ]
    assert about["_SQL_TASK_WROTE"].startswith("SELECT COUNT(*) FROM forge_changes ")
    assert about["_SQL_INSERT_CHANGE"].startswith(
        "INSERT INTO forge_changes (user_id, workspace_id, assignment_id, seq, "
    )
    for name in ("_SQL_CHANGE_SIZES", "_SQL_LIST_CHANGES"):
        assert about[name].startswith("SELECT CAST(seq AS BLOB), CAST(path AS BLOB), ")
        assert "WHERE user_id = ? AND workspace_id = ? AND assignment_id = ?" in about[name]
    # The bounds are worked out without any file's text.
    assert "original" not in about["_SQL_CHANGE_SIZES"]
    assert MAX_WRITES == 400


def test_a_look_at_a_version_15_database_finds_no_change_set_and_changes_nothing(
    db, checkout, monkeypatch
):
    """The decision migration 16 owed (ADR-0022, section 16.8): a version
    15 database is read as it is."""
    assert {15, 16} <= READABLE_VERSIONS
    with monkeypatch.context() as patch_:
        patch_.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:15])
        patch_.setattr("vanthor.memory.sqlite.LATEST_VERSION", 15)
        patch_.setattr("vanthor.memory.sqlite_agents.LATEST_VERSION", 15)
        _store, assignment = approved_assignment(db, checkout, working=False)
    assert raw(db, "PRAGMA user_version") == [(15,)]
    schema = raw(db, "SELECT type, name, sql FROM sqlite_master ORDER BY name")
    looking = SQLiteForgeStore(db, read_only=True)
    assert looking.list_changes(FORGE_SCOPE, assignment.id) == ()
    found = looking.get_assignment(FORGE_SCOPE, assignment.id)
    assert found is not None and found.status == "approved"
    assert len(looking.list_repos(FORGE_SCOPE)) == 1
    with pytest.raises(StorageError, match="reading only"):
        looking.record_write(
            FORGE_SCOPE, assignment.id, _pending(checkout), apply=lambda: None, read=lambda _: None
        )
    assert raw(db, "PRAGMA user_version") == [(15,)]
    assert raw(db, "SELECT type, name, sql FROM sqlite_master ORDER BY name") == schema
    # The first store that writes brings it up to date, and nothing existing changed.
    writing = SQLiteForgeStore(db)
    assert raw(db, "PRAGMA user_version") == [(LATEST_VERSION,)]
    after = raw(db, "SELECT type, name, sql FROM sqlite_master ORDER BY name")
    # Migration 18 (slice 4) is the one that touches a table that was there:
    # the ledger gets a column, and `before_review` shows it without.
    assert [
        row
        for row in before_review(after)
        if "forge_changes" not in row[1] and "forge_stages" not in row[1]
    ] == schema
    assert writing.list_changes(FORGE_SCOPE, assignment.id) == ()
    # Slice 3 (decision 43): an assignment that is `approved` was never
    # started, and nothing is written for it. (Slice 2 wrote here.)
    refused_write = write(Calls(writing, found), "src/calc.py", ADDED, CALC)
    assert "written" not in refused_write and "nothing is written" in refused(refused_write)


# ================================================================ the diff
def test_a_diff_is_the_one_git_reads():
    assert file_diff("src/calc.py", CALC, ADDED) == (
        "diff --git a/src/calc.py b/src/calc.py\n"
        "--- a/src/calc.py\n"
        "+++ b/src/calc.py\n"
        "@@ -1,2 +1,6 @@\n"
        "+def add(a, b):\n"
        "+    return a + b\n"
        "+\n"
        "+\n"
        " def sub(a, b):\n"
        "     return a - b\n"
    )
    assert file_diff("src/new.py", None, "X = 1\n") == (
        "diff --git a/src/new.py b/src/new.py\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/src/new.py\n"
        "@@ -0,0 +1 @@\n"
        "+X = 1\n"
    )
    # A file that was made empty, and one that was created empty.
    assert file_diff("a.py", "x\ny\n", "") == (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,2 +0,0 @@\n-x\n-y\n"
    )
    assert file_diff("a.py", None, "") == "diff --git a/a.py b/a.py\nnew file mode 100644\n"
    assert file_diff("a.py", "", "x\n").endswith("@@ -0,0 +1 @@\n+x\n")
    # A last line without a line ending is said the way git says it.
    assert file_diff("a.py", "one\ntwo", "one\ntwo\nthree") == (
        "diff --git a/a.py b/a.py\n"
        "--- a/a.py\n"
        "+++ b/a.py\n"
        "@@ -1,2 +1,3 @@\n"
        " one\n"
        "-two\n"
        "\\ No newline at end of file\n"
        "+two\n"
        "+three\n"
        "\\ No newline at end of file\n"
    )
    assert "-two\n\\ No newline at end of file\n+two\n" in file_diff("a.py", "two", "two\n")
    # Nothing changed: nothing.
    assert file_diff("a.py", "x\n", "x\n") == "" and file_diff("a.py", "", "") == ""
    # Three lines of context, and more when asked.
    numbered = "".join(f"{n}\n" for n in range(1, 21))
    changed = numbered.replace("10\n", "ten\n")
    assert "@@ -7,7 +7,7 @@\n 7\n 8\n 9\n-10\n+ten\n 11\n 12\n 13\n" in file_diff(
        "n", numbered, changed
    )
    assert "@@ -1,20 +1,20 @@" in file_diff("n", numbered, changed, context=10)


def test_a_diff_splits_lines_where_git_does_and_nowhere_else():
    """A carriage return, a form feed and a line separator are part of a
    line. ``str.splitlines`` would make three lines of this one."""
    before = "a\rb\x0cc\u2028d\r\nnext\n"
    diff = file_diff("a.txt", before, before + "more\n")
    assert diff.count("\n") == 7 and " a\rb\x0cc\u2028d\r\n next\n+more\n" in diff
    assert patch([("b.py", None, "b\n"), ("a.py", None, "a\n"), ("c.py", "x", "x")]) == (
        file_diff("a.py", None, "a\n") + file_diff("b.py", None, "b\n")
    )
    assert patch([]) == "" and patch_hash("") == hashlib.sha256(b"").hexdigest()


# ================================================================ the change set as shown
def test_a_change_set_is_the_first_text_of_each_file_against_what_is_there_now(
    calls, approved, checkout
):
    store, assignment = approved
    assert write(calls, "src/calc.py", "# first try\n", CALC)["written"]
    assert write(calls, "src/calc.py", ADDED, "# first try\n")["written"]
    assert write(calls, "src/new.py", "X = 1\n")["written"]
    assert write(calls, "src/back.py", "tmp\n")["written"]
    (checkout / "src" / "same.py").write_text("same\n", encoding="utf-8", newline="\n")
    assert write(calls, "src/same.py", "other\n", "same\n")["written"]
    assert write(calls, "src/same.py", "same\n", "other\n")["written"]
    view = assemble(store.list_changes(FORGE_SCOPE, assignment.id), assignment.approval)
    assert [(f.path, f.created, f.writes, f.unchanged, f.problem) for f in view.files] == [
        ("src/back.py", True, 1, False, ""),
        ("src/calc.py", False, 2, False, ""),
        ("src/new.py", True, 1, False, ""),
        ("src/same.py", False, 2, True, ""),
    ]
    assert (view.writes, view.invalid_rows, view.problems) == (6, 0, ())
    assert view.total_bytes == 4 + len(ADDED) + 6 + 5
    # From the text before the first write, not from the try in between.
    assert view.patch == (
        file_diff("src/back.py", None, "tmp\n")
        + file_diff("src/calc.py", CALC, ADDED)
        + file_diff("src/new.py", None, "X = 1\n")
    )
    assert "first try" not in view.patch and "same" not in view.patch
    assert view.sha256 == hashlib.sha256(view.patch.encode()).hexdigest()
    # Asked again, it is the same patch with the same hash.
    again = assemble(store.list_changes(FORGE_SCOPE, assignment.id), assignment.approval)
    assert again == view


def test_a_file_that_is_not_what_its_last_row_says_is_a_problem_and_in_no_patch(
    calls, approved, checkout, tmp_path
):
    store, assignment = approved
    for name in ("edited", "removed", "linked", "kept", "grown"):
        assert write(calls, f"src/{name}.py", f"{name} = 1\n")["written"]
    (checkout / "src" / "edited.py").write_text("edited = 2\n", encoding="utf-8", newline="\n")
    (checkout / "src" / "removed.py").unlink()
    (checkout / "src" / "linked.py").unlink()
    (tmp_path / "elsewhere.py").write_text("linked = 1\n", encoding="utf-8", newline="\n")
    if LINKS:
        (checkout / "src" / "linked.py").symlink_to(tmp_path / "elsewhere.py")
    else:
        # Where no link can be made: something else that is not a file.
        (checkout / "src" / "linked.py").mkdir()
    (checkout / "src" / "grown.py").write_bytes(b"x" * 200_001)
    view = assemble(store.list_changes(FORGE_SCOPE, assignment.id), assignment.approval)
    problems = {file.path: file.problem for file in view.files}
    assert problems["src/kept.py"] == ""
    assert "changed outside VANTHOR" in problems["src/edited.py"]
    assert "removed outside the change set" in problems["src/removed.py"]
    assert "can't be read now" in problems["src/linked.py"]
    assert "can't be read now" in problems["src/grown.py"]
    assert len(view.problems) == 4 and all(p.startswith("src/") for p in view.problems)
    # The patch holds the one file that is as it was left, and nothing of the others.
    assert view.patch == file_diff("src/kept.py", None, "kept = 1\n")


def _row(number: int, name: str, before: str | None, after: str, **changes: object) -> Change:
    values: dict[str, object] = {
        "assignment_id": "fa_000000000001",
        "seq": number,
        "path": name,
        "before_sha256": ABSENT if before is None else content_hash(before),
        "after_sha256": content_hash(after),
        "after_bytes": len(after.encode()),
        "original": before,
        "created_at": datetime(2026, 11, 26, 12, tzinfo=UTC),
    }
    values.update(changes)
    return Change(**values)  # type: ignore[arg-type]


def test_rows_that_do_not_follow_from_each_other_are_a_problem(checkout):
    approval = Approval(
        base_commit=COMMIT,
        checkout=str(checkout),
        repo_revision="r1",
        writable=("src/**", "*.toml"),
        protected=(),
    )
    (checkout / "src" / "a.py").write_text("three\n", encoding="utf-8", newline="\n")
    (checkout / "pyproject.toml").write_text("x\n", encoding="utf-8", newline="\n")
    good = [
        _row(1, "src/a.py", "one\n", "two\n"),
        _row(2, "src/a.py", "two\n", "three\n", original=None),
    ]
    assert assemble(good, approval).problems == ()
    assert assemble(good, approval).patch == file_diff("src/a.py", "one\n", "three\n")
    cases = {
        "do not follow": [good[0], _row(2, "src/a.py", "other\n", "three\n", original=None)],
        "do not follow from": [good[0], _row(2, "src/a.py", "two\n", "three\n")],
        "first row does not hold": [_row(1, "src/a.py", "one\n", "three\n", original=None)],
        "first row does not hold the": [_row(1, "src/a.py", "one\n", "three\n", original="x")],
        "first row does not hold the text": [_row(1, "src/a.py", None, "three\n", original="x")],
        # A path this VANTHOR would not write, whatever a row says.
        "not a path this assignment may write": [_row(1, "pyproject.toml", None, "x\n")],
        "may write": [_row(1, "docs/a.md", None, "x\n")],
    }
    for words, rows in cases.items():
        view = assemble(rows, approval)
        assert len(view.problems) == 1 and words in view.problems[0], (words, view.problems)
        assert view.patch == ""
    assert Change.model_fields["seq"].metadata  # a row's number is bounded
    for bad in ({"seq": 0}, {"seq": MAX_WRITES + 1}, {"path": ".git/x"}, {"after_bytes": 200_001}):
        with pytest.raises(ValidationError):
            _row(1, "src/a.py", None, "x", **bad)


def test_an_export_is_recorded_with_the_file_it_wrote_or_not_at_all(approved, db):
    store, assignment = approved
    done: list[str] = []
    store.record_export(
        FORGE_SCOPE,
        assignment.id,
        patch_sha256="a" * 64,
        files=2,
        patch_bytes=120,
        actor="os:test",
        apply=lambda: done.append("written"),
    )
    assert done == ["written"]
    assert records(db)[-1] == (
        FORGE_PATCH_EXPORTED,
        {"assignment": assignment.id, "files": 2, "bytes": 120, "patch_sha256": "a" * 64},
    )
    for failure in (FileRefused("write_failed", "the file exists"), OSError(28, "full")):
        with pytest.raises(StorageError):
            store.record_export(
                FORGE_SCOPE,
                assignment.id,
                patch_sha256="b" * 64,
                files=1,
                patch_bytes=1,
                actor="os:test",
                apply=lambda failure=failure: (_ for _ in ()).throw(failure),
            )
        assert records(db)[-1] == (
            FORGE_REFUSED,
            {"assignment": assignment.id, "what": "export", "reason": "write_failed"},
        )
    assert [kind for kind, _data in records(db)].count(FORGE_PATCH_EXPORTED) == 1
    for arguments in ({"patch_sha256": "short"}, {"assignment_id": "fa_ffffffffffff"}):
        values = {"assignment_id": assignment.id, "patch_sha256": "c" * 64} | arguments
        with pytest.raises(StorageError):
            store.record_export(
                FORGE_SCOPE,
                values["assignment_id"],
                patch_sha256=values["patch_sha256"],
                files=1,
                patch_bytes=1,
                actor="os:test",
                apply=lambda: done.append("never"),
            )
    assert done == ["written"]
