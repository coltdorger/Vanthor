"""Two looks at a whole database file, for the operator view (ADR-0024,
sections 7 and 18): its schema version, and which workspaces of one user
have agents, a queue, budgets or recorded runs.

Both open the file for reading only (:class:`SQLiteDatabase` with
``read_only=True``): nothing is created, migrated or written, and the file
is read at the schema version it has.

**The one statement family here that is not scoped to a workspace** is
:data:`_SQL_WORKSPACES_IN`: it is how ``vanthor status --all-workspaces``
learns which workspaces to ask about. It is scoped to the user, returns
names of workspaces and nothing else, and every row the screen then shows
is read by a statement that names the user and the workspace.
"""

from __future__ import annotations

from pathlib import Path

from vanthor.core.errors import StorageError
from vanthor.memory.sqlite import LATEST_VERSION, SQLiteDatabase, schema_version

_SQL_TABLE_EXISTS = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?"
# Where a workspace's operator view begins: its agents, its queue, its
# budgets and its recorded runs. One constant statement per table, because a
# table's name can't be a bound parameter and no statement is assembled at
# run time. A table an older database lacks is asked nothing.
#
# The proposals' and the assignments' tables are not asked, on purpose: each
# is named only by the store a person decides with (two tests hold that),
# and a proposal can't exist without a task. A workspace that holds nothing
# but an assignment's draft is not found (ADR-0024, decision 61).
_SQL_WORKSPACES_IN: tuple[tuple[str, str], ...] = (
    ("agents", "SELECT DISTINCT workspace_id FROM agents WHERE user_id = ?"),
    ("agent_tasks", "SELECT DISTINCT workspace_id FROM agent_tasks WHERE user_id = ?"),
    ("workspace_budgets", "SELECT DISTINCT workspace_id FROM workspace_budgets WHERE user_id = ?"),
    ("usage_runs", "SELECT DISTINCT workspace_id FROM usage_runs WHERE user_id = ?"),
)


def read_schema_version(path: Path) -> int | None:
    """The schema version of the database file at ``path``, or None when
    there is no file."""
    if not path.is_file():
        return None
    database = SQLiteDatabase(path, read_only=True)
    with database.transaction(write=False) as connection:
        return schema_version(connection)


def read_workspaces(path: Path, user_id: str) -> tuple[str, ...]:
    """The workspaces of ``user_id`` that have agents, tasks, budgets or
    recorded runs in the database at ``path``, sorted. Another user's
    workspaces are not named."""
    if not path.is_file():
        return ()
    database = SQLiteDatabase(path, read_only=True)
    found: set[str] = set()
    with database.transaction(write=False) as connection:
        version = schema_version(connection)
        if version > LATEST_VERSION:
            raise StorageError(
                f"the database at {path} has schema version {version}, and this VANTHOR "
                f"only knows versions up to {LATEST_VERSION}: upgrade VANTHOR to use it"
            )
        for table, statement in _SQL_WORKSPACES_IN:
            if connection.execute(_SQL_TABLE_EXISTS, (table,)).fetchone() is None:
                continue
            found.update(str(row[0]) for row in connection.execute(statement, (user_id,)))
    return tuple(sorted(found))
