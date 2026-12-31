"""The SQLite store of recorded tool effects (ADR-0031).

The rows of :mod:`vanthor.memory.effects`, in the same file as the tasks
they belong to (migration 27 in :mod:`vanthor.memory.sqlite`), under the
same connection rules: one connection per operation, explicit transactions,
bound parameters only, the scope in every key and every statement.

What is specific to this store:

* **A write names the claim.** :meth:`SQLiteTaskEffects.begin` and
  :meth:`~SQLiteTaskEffects.end` compare the lease token inside their write
  transaction, with the function every other write of a worker uses. A
  worker that lost its task records no new call, so its runtime starts
  none, and closes none: a row it left open stays open.
* **The queue reads these rows itself.** Whether a task goes back to the
  queue is decided inside the transaction that ends its run
  (:mod:`vanthor.memory.sqlite_agents`), from the rows as they are then.
  This store only writes them and lists them.
* **No audit record per row.** That the call was allowed is already in the
  audit log. What a person decides about these rows (``agents retry
  --effects-reviewed``) is recorded there, by the queue.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import ValidationError

from vanthor.core.errors import StorageError
from vanthor.memory.effects import EffectStart, TaskEffect
from vanthor.memory.sqlite import DEFAULT_BUSY_TIMEOUT_SECONDS, SQLiteDatabase
from vanthor.memory.sqlite_agents import (
    EFFECTS_VERSION,
    _held,
    _moment,
    _now,
    _optional_moment,
    _stamp,
    readable_version,
)
from vanthor.memory.store import Scope

# One run records at most this many calls. A run's tool calls are bounded
# far below it (``max_tool_calls``): this is the store's own bound, whatever
# its caller counted.
MAX_RUN_EFFECTS = 1000

_SQL_RUN_OF_TASK = "SELECT runs FROM agent_tasks WHERE user_id = ? AND workspace_id = ? AND id = ?"
_SQL_NEXT_SEQ = (
    "SELECT COALESCE(MAX(seq), 0) + 1 FROM agent_task_effects "
    "WHERE user_id = ? AND workspace_id = ? AND task_id = ? AND run = ?"
)
_SQL_INSERT_EFFECT = (
    "INSERT INTO agent_task_effects "
    "(user_id, workspace_id, task_id, run, seq, execution_id, tool_call_id, tool, plugin, "
    "repeat_safe, started_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_SQL_END_EFFECT = (
    "UPDATE agent_task_effects SET ended_at = ?, outcome = ?, code = ? "
    "WHERE user_id = ? AND workspace_id = ? AND task_id = ? AND run = ? AND seq = ? "
    "AND outcome = ''"
)
_SQL_LIST_EFFECTS = (
    "SELECT run, seq, execution_id, tool_call_id, tool, plugin, repeat_safe, started_at, "
    "ended_at, outcome, code, reviewed_at, reviewed_by FROM agent_task_effects "
    "WHERE user_id = ? AND workspace_id = ? AND task_id = ? ORDER BY run, seq"
)


class SQLiteTaskEffects:
    """A :class:`~vanthor.memory.effects.TaskEffects` in the SQLite file the
    tasks are in. It never keeps a connection open. ``read_only=True`` is
    the store of a command that only looks: it migrates nothing and can't
    write."""

    def __init__(
        self,
        path: Path,
        *,
        busy_timeout_seconds: float = DEFAULT_BUSY_TIMEOUT_SECONDS,
        read_only: bool = False,
    ) -> None:
        self._database = SQLiteDatabase(
            path,
            busy_timeout_seconds=busy_timeout_seconds,
            label="agent database",
            read_only=read_only,
        )
        if not read_only:
            self._database.prepare()

    @property
    def path(self) -> Path:
        return self._database.path

    def recording(self) -> bool:
        """Whether this database has the table. A store that writes brings
        its database up to date when it is opened, so this is false only
        where the code's own list of migrations ends before migration 27:
        a worker of such a version recorded no call, and its queue asks for
        none (every statement that names the table asks for the version
        first, like those of every table added since version 7)."""
        with self._database.transaction(write=False) as connection:
            return readable_version(self._database, connection) >= EFFECTS_VERSION

    def begin(
        self, scope: Scope, task_id: str, run: int, lease_token: str, start: EffectStart
    ) -> int:
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=True) as connection:
            current = connection.execute(_SQL_RUN_OF_TASK, (*key, task_id)).fetchone()
            if (
                _held(connection, scope, task_id, lease_token) is None
                or current is None
                or current[0] != run
            ):
                raise StorageError(
                    f"task {task_id} is not this worker's any more: the call was not recorded"
                )
            (seq,) = connection.execute(_SQL_NEXT_SEQ, (*key, task_id, run)).fetchone()
            seq = int(seq)
            if seq > MAX_RUN_EFFECTS:
                raise StorageError(
                    f"run {run} of task {task_id} has recorded {MAX_RUN_EFFECTS} tool calls "
                    "that may change something, and records no more"
                )
            connection.execute(
                _SQL_INSERT_EFFECT,
                (
                    *key,
                    task_id,
                    run,
                    seq,
                    start.execution_id,
                    start.tool_call_id,
                    start.tool,
                    start.plugin,
                    1 if start.repeat_safe else 0,
                    _stamp(_now()),
                ),
            )
        return seq

    def end(
        self,
        scope: Scope,
        task_id: str,
        run: int,
        lease_token: str,
        seq: int,
        *,
        answered: bool,
        code: str = "",
    ) -> bool:
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=True) as connection:
            if _held(connection, scope, task_id, lease_token) is None:
                return False
            written = connection.execute(
                _SQL_END_EFFECT,
                (
                    _stamp(_now()),
                    "answered" if answered else "unknown",
                    "" if answered else code,
                    *key,
                    task_id,
                    run,
                    seq,
                ),
            ).rowcount
        return written == 1

    def list_effects(self, scope: Scope, task_id: str) -> tuple[TaskEffect, ...]:
        with self._database.transaction(write=False) as connection:
            if readable_version(self._database, connection) < EFFECTS_VERSION:
                # A database from before these rows has none: nothing of it
                # was ever recorded, which is not the same as "all answered".
                return ()
            rows = connection.execute(
                _SQL_LIST_EFFECTS, (scope.user_id, scope.workspace_id, task_id)
            ).fetchall()
        return tuple(_effect(task_id, row) for row in rows)


def _effect(task_id: str, row: tuple[object, ...]) -> TaskEffect:
    (
        run,
        seq,
        execution_id,
        tool_call_id,
        tool,
        plugin,
        repeat_safe,
        started_at,
        ended_at,
        outcome,
        code,
        reviewed_at,
        reviewed_by,
    ) = row
    what = f"a recorded tool call of task {task_id}"
    try:
        return TaskEffect(
            task_id=task_id,
            run=run,  # type: ignore[arg-type]  # validated by the model
            seq=seq,  # type: ignore[arg-type]
            execution_id=str(execution_id),
            tool_call_id=str(tool_call_id),
            tool=str(tool),
            plugin=str(plugin),
            repeat_safe=bool(repeat_safe),
            started_at=_moment(started_at, what),
            ended_at=_optional_moment(ended_at, what),
            # Only the one word reads as answered. Anything else a row
            # could hold is not known.
            outcome="answered" if outcome == "answered" else "unknown" if outcome else "open",
            code=str(code),
            reviewed_at=_optional_moment(reviewed_at, what),
            reviewed_by=str(reviewed_by),
        )
    except ValidationError:
        raise StorageError(f"{what} can't be read") from None
