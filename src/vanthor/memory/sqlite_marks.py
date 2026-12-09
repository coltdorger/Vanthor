"""The local-only mark of a workspace (ADR-0024, section 9.4).

One stored fact per workspace: its content may be sent only to a model on
this machine. ``vanthor policy providers local-only`` sets it, ``... any``
clears it after a question, and both are audited in the write that changes
the row. Nothing else writes it: no setting, no tool and no model.

It only narrows. A workspace with no row has no mark, and so has a database
from before the table existed: nothing could have set one there.

:func:`read_local_only` is what a run asks before it builds anything. It
creates no file and migrates nothing, and a database that can't be read is
an error, never "not marked".
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from vanthor.memory.audit import WORKSPACE_LOCAL_ONLY, AuditEntry
from vanthor.memory.sqlite import SQLiteDatabase
from vanthor.memory.sqlite_security import append_record
from vanthor.memory.store import Scope

_TABLE_EXISTS = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'workspace_marks'"
_SQL_READ = "SELECT local_only FROM workspace_marks WHERE user_id = ? AND workspace_id = ?"
_SQL_WRITE = (
    "INSERT INTO workspace_marks (user_id, workspace_id, local_only, updated_at, updated_by) "
    "VALUES (?, ?, ?, ?, ?) ON CONFLICT (user_id, workspace_id) DO UPDATE SET "
    "local_only = excluded.local_only, updated_at = excluded.updated_at, "
    "updated_by = excluded.updated_by"
)


def read_local_only(path: Path, scope: Scope) -> bool:
    """Whether ``scope`` is marked local-only in the database at ``path``."""
    if not path.is_file():
        return False
    database = SQLiteDatabase(path, label="workspace database", read_only=True)
    with database.transaction(write=False) as connection:
        if connection.execute(_TABLE_EXISTS).fetchone() is None:
            return False
        row = connection.execute(_SQL_READ, (scope.user_id, scope.workspace_id)).fetchone()
    return row is not None and bool(row[0])


def write_local_only(path: Path, scope: Scope, local_only: bool, *, actor: str) -> bool:
    """Set or clear the mark, with its audit record, in one write. Returns
    whether anything changed. Creates and migrates the database."""
    database = SQLiteDatabase(path, label="workspace database")
    database.prepare()
    key, now = (scope.user_id, scope.workspace_id), datetime.now(UTC)
    with database.transaction(write=True) as connection:
        row = connection.execute(_SQL_READ, key).fetchone()
        if (row is not None and bool(row[0])) == local_only:
            return False
        connection.execute(_SQL_WRITE, (*key, int(local_only), now.isoformat(), actor))
        append_record(
            connection,
            scope,
            AuditEntry(type=WORKSPACE_LOCAL_ONLY, actor=actor, data={"local_only": local_only}),
            now,
        )
    return True
