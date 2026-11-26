"""The SQLite store of run event logs (ADR-0020, slice 3).

The events of background runs, in the same file as the tasks they belong to
(migration 9 in :mod:`vanthor.memory.sqlite`), under the same connection
rules: one connection per operation, explicit transactions, bound parameters
only, the scope in every key and every statement.

What is specific to this store:

* **A write names the claim.** :meth:`SQLiteRunLog.append` compares the
  lease token inside its write transaction, with the function every other
  write of a worker uses. A worker that lost its task writes nothing.
* **No audit record.** A log line is not a decision and changes no state
  that anything acts on. The audit log has its own record of the claim, of
  every policy decision of the run and of its end.
* **A run's log has an end.** The store refuses a row past the bound of one
  run, whatever its caller counted.
* **Rows are untrusted when read back.** One that is not an event is
  returned as that, and does not keep the others from being read.

There is no method that removes a row yet: retention is slice 4.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

from pydantic import ValidationError

from vanthor.core.errors import StorageError
from vanthor.memory.runlog import MAX_RUN_EVENTS, EventRow, InvalidEvent, StoredEvent
from vanthor.memory.sqlite import DEFAULT_BUSY_TIMEOUT_SECONDS, SQLiteDatabase
from vanthor.memory.sqlite_agents import _held, _moment, _stamp
from vanthor.memory.store import Scope

# The log's own last row comes on top of a run's events.
_ROOM = MAX_RUN_EVENTS + 1

_SQL_TABLE_EXISTS = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?"
_SQL_RUN_OF_TASK = "SELECT runs FROM agent_tasks WHERE user_id = ? AND workspace_id = ? AND id = ?"
_SQL_COUNT_EVENTS = (
    "SELECT COUNT(*) FROM agent_run_events "
    "WHERE user_id = ? AND workspace_id = ? AND task_id = ? AND run = ?"
)
_SQL_INSERT_EVENT = (
    "INSERT INTO agent_run_events (user_id, workspace_id, task_id, run, seq, at, type, data, cut) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_SQL_LIST_EVENTS = (
    "SELECT run, seq, at, type, data, cut FROM agent_run_events "
    "WHERE user_id = ? AND workspace_id = ? AND task_id = ? AND (? IS NULL OR run = ?) "
    "ORDER BY run, seq"
)


class SQLiteRunLog:
    """A :class:`~vanthor.memory.runlog.RunLog` in the SQLite file the tasks
    are in. It never keeps a connection open."""

    def __init__(
        self, path: Path, *, busy_timeout_seconds: float = DEFAULT_BUSY_TIMEOUT_SECONDS
    ) -> None:
        self._database = SQLiteDatabase(
            path, busy_timeout_seconds=busy_timeout_seconds, label="agent database"
        )
        self._database.prepare()

    @property
    def path(self) -> Path:
        return self._database.path

    def append(
        self, scope: Scope, task_id: str, run: int, lease_token: str, rows: Sequence[EventRow]
    ) -> bool:
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=True) as connection:
            if _held(connection, scope, task_id, lease_token) is None:
                return False
            current = connection.execute(_SQL_RUN_OF_TASK, (*key, task_id)).fetchone()
            if current is None or current[0] != run:
                return False
            (stored,) = connection.execute(_SQL_COUNT_EVENTS, (*key, task_id, run)).fetchone()
            if int(stored) + len(rows) > _ROOM:
                raise StorageError(
                    f"the event log of run {run} of task {task_id} is full "
                    f"({MAX_RUN_EVENTS} events)"
                )
            for row in rows:
                connection.execute(
                    _SQL_INSERT_EVENT,
                    (
                        *key,
                        task_id,
                        run,
                        row.seq,
                        _stamp(row.at),
                        row.type,
                        row.data,
                        1 if row.cut else 0,
                    ),
                )
            return True

    def list_events(
        self, scope: Scope, task_id: str, *, run: int | None = None
    ) -> tuple[StoredEvent | InvalidEvent, ...]:
        with self._database.transaction(write=False) as connection:
            rows = connection.execute(
                _SQL_LIST_EVENTS, (scope.user_id, scope.workspace_id, task_id, run, run)
            ).fetchall()
        return tuple(_event(task_id, row) for row in rows)


def has_run_log_table(path: Path) -> bool:
    """Whether the database at ``path`` exists and has the table of run
    events. Changes nothing: a reader treats an older database as empty."""
    if not path.is_file():
        return False
    database = SQLiteDatabase(path, label="agent database")
    with database.transaction(write=False) as connection:
        return connection.execute(_SQL_TABLE_EXISTS, ("agent_run_events",)).fetchone() is not None


def _event(task_id: str, row: tuple[object, ...]) -> StoredEvent | InvalidEvent:
    run, seq, at, type_, data, cut = row
    try:
        loaded = json.loads(str(data))
        if not isinstance(loaded, dict):
            raise ValueError("not an object")
        return StoredEvent(
            task_id=task_id,
            run=run,  # type: ignore[arg-type]  # validated by the model
            seq=seq,  # type: ignore[arg-type]
            at=_moment(at, "a stored event"),
            type=str(type_),
            data=loaded,
            cut=bool(cut),
        )
    except (ValueError, ValidationError, StorageError):
        return InvalidEvent(
            task_id=task_id,
            run=run if isinstance(run, int) else 0,
            seq=seq if isinstance(seq, int) else 0,
        )
