"""Process interruption at the boundary between checkout bytes and the change ledger."""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest

from tests.forge_helpers import FORGE_SCOPE, Calls, approved_assignment, lease_of, make_checkout
from vanthor.forge import files
from vanthor.forge.changeset import assemble
from vanthor.memory.forge import ABSENT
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
