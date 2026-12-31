"""The SQLite adapter of retention (ADR-0020, slice 4).

The one module with a statement that deletes a task, a run or a stored
event. The connection rules are those of :mod:`vanthor.memory.sqlite`: one
connection per operation, explicit transactions, bound parameters only, the
scope in every statement.

What is specific to this store:

* **Every DELETE names the statuses a task may be removed in.** Not only
  the statement that chooses the tasks: the ones that remove a task, its
  runs and its events each say ``completed``, ``failed`` or ``cancelled``
  in their own ``WHERE``. A wrong list of IDs could not make them remove
  work that is queued or running.
* **No cascade.** A task's events, then its runs, then the task, by three
  statements that are written down here. A foreign key that deleted for us
  would also delete from a table a later migration adds, without anyone
  having decided that.
* **One task that can't be removed does not stop the prune.** Each task is
  a step of its own in the transaction (a savepoint). What the database
  refuses about one is undone for that one and counted.
* **The audit record is appended before the transaction commits**, by the
  function every other change uses. The audit log and the usage ledger are
  in no statement of this module.
* **A batch is short, and counts nothing.** The five counts of a look
  read every old task. They are made by the look, and once more by the
  first batch under the write lock (to refuse a removal that grew since
  it was shown). No later batch makes them: a batch reads the rows it
  removes and no others. Events that go for their age alone are removed a
  batch of tasks at a time as well, never in one statement.
* **Nothing is parsed.** A prune reads IDs, statuses and keys, and compares
  ``finished_at`` as the text it is (it is always written in UTC with one
  width). A stored row that would not validate as a task can still be
  removed, which is the one thing left to do with it.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from vanthor.core.errors import StorageError
from vanthor.memory.audit import RETENTION_PRUNED, AuditEntry
from vanthor.memory.retention import (
    CURSOR_END,
    DEFAULT_PRUNE_BATCH,
    MAX_PRUNE_BATCH,
    PruneRequest,
    PruneResult,
)
from vanthor.memory.sqlite import (
    DEFAULT_BUSY_TIMEOUT_SECONDS,
    LATEST_VERSION,
    Connection,
    SQLiteDatabase,
    schema_version,
)
from vanthor.memory.sqlite_security import append_record
from vanthor.memory.store import Scope

# The first schema version with everything a prune looks at: the stored
# events and the chain columns (migration 9).
OLDEST_PRUNABLE_VERSION = 9

# A task that is over. Written into every statement below that removes
# something, and into the one that chooses.
_OVER = "status IN ('completed', 'failed', 'cancelled')"
# The finished tasks of the scope that ended before a moment. Parameters:
# user, workspace, the moment, the agent twice (or NULL twice).
_OLD = (
    f"t.user_id = ? AND t.workspace_id = ? AND t.{_OVER} AND t.finished_at IS NOT NULL "
    "AND t.finished_at < ? AND (? IS NULL OR t.agent_id = ?)"
)
# Its trigger chain still has a task queued or running. A chain is bounded
# by counting its tasks, so its old members stay until it is over.
_CHAIN_GOES_ON = (
    "EXISTS (SELECT 1 FROM agent_tasks AS o WHERE o.user_id = t.user_id "
    "AND o.workspace_id = t.workspace_id AND o.status IN ('queued', 'running') "
    "AND (o.id = CASE WHEN t.chain_root != '' THEN t.chain_root ELSE t.id END "
    "OR (o.chain_root != '' "
    "AND o.chain_root = CASE WHEN t.chain_root != '' THEN t.chain_root ELSE t.id END)))"
)
# It is the task a schedule or a trigger last queued, or the one a schedule
# last counted: what they look at to decide what to do next.
_IS_NEWEST = (
    "(EXISTS (SELECT 1 FROM agent_schedules AS s WHERE s.user_id = t.user_id "
    "AND s.workspace_id = t.workspace_id "
    "AND (s.last_task_id = t.id OR s.counted_task_id = t.id)) "
    "OR EXISTS (SELECT 1 FROM agent_triggers AS g WHERE g.user_id = t.user_id "
    "AND g.workspace_id = t.workspace_id AND g.last_task_id = t.id))"
)
_SQL_TABLE_EXISTS = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?"
_GOES = f"{_OLD} AND NOT {_CHAIN_GOES_ON} AND NOT {_IS_NEWEST}"

_SQL_CANDIDATES = (
    "SELECT t.id, t.agent_id, t.status, t.dedupe_key, t.queue_seq FROM agent_tasks AS t "  # noqa: S608 - constants only
    f"WHERE {_GOES} AND t.queue_seq > ? ORDER BY t.queue_seq LIMIT ?"
)
_SQL_COUNT_TASKS = (
    "SELECT t.status, COUNT(*), SUM(t.dedupe_key != '') FROM agent_tasks AS t "  # noqa: S608 - constants only
    f"WHERE {_GOES} GROUP BY t.status ORDER BY t.status"
)
_SQL_COUNT_KEPT_CHAIN = f"SELECT COUNT(*) FROM agent_tasks AS t WHERE {_OLD} AND {_CHAIN_GOES_ON}"  # noqa: S608 - constants only
_SQL_COUNT_KEPT_NEWEST = (
    "SELECT COUNT(*) FROM agent_tasks AS t "  # noqa: S608 - constants only
    f"WHERE {_OLD} AND NOT {_CHAIN_GOES_ON} AND {_IS_NEWEST}"
)
_SQL_COUNT_RUNS = (
    "SELECT COUNT(*) FROM agent_runs AS r "  # noqa: S608 - constants only
    "WHERE r.user_id = ? AND r.workspace_id = ? AND r.task_id IN ("
    f"SELECT t.id FROM agent_tasks AS t WHERE {_GOES})"
)
# The events a look counts: those of the tasks that go, and those that are
# removed for their age alone. A moment that was not asked for is NULL, and
# nothing is before NULL.
_SQL_COUNT_EVENTS = (
    "SELECT COUNT(*) FROM agent_run_events AS e "  # noqa: S608 - constants only
    "WHERE e.user_id = ? AND e.workspace_id = ? AND (e.task_id IN ("
    f"SELECT t.id FROM agent_tasks AS t WHERE {_GOES}) OR e.task_id IN ("
    f"SELECT t.id FROM agent_tasks AS t WHERE {_OLD}))"
)
# The old tasks that still have stored events, a batch at a time: whose
# events go for their age alone. Parameters: ``_OLD``, a cursor, a limit.
_SQL_TASKS_WITH_OLD_EVENTS = (
    "SELECT t.id, t.queue_seq FROM agent_tasks AS t "  # noqa: S608 - constants only
    f"WHERE {_OLD} AND t.queue_seq > ? AND EXISTS (SELECT 1 FROM agent_run_events AS e "
    "WHERE e.user_id = t.user_id AND e.workspace_id = t.workspace_id AND e.task_id = t.id) "
    "ORDER BY t.queue_seq LIMIT ?"
)
# Removing, in the order the foreign keys ask for: events, runs, the task.
_OWN_TASK_IS_OVER = (
    "task_id IN (SELECT t.id FROM agent_tasks AS t WHERE t.user_id = ? AND t.workspace_id = ? "  # noqa: S608 - constants only
    f"AND t.id = ? AND t.{_OVER})"
)
_SQL_DELETE_TASK_EVENTS = (
    "DELETE FROM agent_run_events WHERE user_id = ? AND workspace_id = ? AND task_id = ? "  # noqa: S608 - constants only
    f"AND {_OWN_TASK_IS_OVER}"
)
# The recorded tool calls of a task (ADR-0031) go with it, like its runs:
# they are facts about its runs and mean nothing without them. They are not
# counted in what a prune shows. Only in a database that has the table.
_SQL_DELETE_TASK_EFFECTS = (
    "DELETE FROM agent_task_effects WHERE user_id = ? AND workspace_id = ? AND task_id = ? "  # noqa: S608 - constants only
    f"AND {_OWN_TASK_IS_OVER}"
)
_EFFECTS_VERSION = 27
_SQL_DELETE_TASK_RUNS = (
    "DELETE FROM agent_runs WHERE user_id = ? AND workspace_id = ? AND task_id = ? "  # noqa: S608 - constants only
    f"AND {_OWN_TASK_IS_OVER}"
)
_SQL_DELETE_TASK = (
    f"DELETE FROM agent_tasks WHERE user_id = ? AND workspace_id = ? AND id = ? AND {_OVER}"  # noqa: S608 - constants only
)
# The key of a task that goes stays taken. OR IGNORE: a key can only be in
# the table once, and it is there for the first task that held it.
_SQL_KEEP_KEY = (
    "INSERT OR IGNORE INTO agent_pruned_keys "
    "(user_id, workspace_id, agent_id, dedupe_key, task_id, pruned_at) VALUES (?, ?, ?, ?, ?, ?)"
)


def _now() -> datetime:
    return datetime.now(UTC)


def _stamp(moment: datetime) -> str:
    """UTC with microseconds: the text ``finished_at`` is compared as."""
    try:
        return moment.astimezone(UTC).isoformat(timespec="microseconds")
    except (OverflowError, ValueError):
        raise StorageError("a date and time must be expressible in UTC") from None


class SQLiteRetention:
    """A :class:`~vanthor.memory.retention.Retention` in one SQLite file.

    ``read_only=True`` is the store of a look: it creates nothing, migrates
    nothing and can't write. It reads a database from slice 3 on, and says
    what brings an older one up to date.
    """

    def __init__(
        self,
        path: Path,
        *,
        busy_timeout_seconds: float = DEFAULT_BUSY_TIMEOUT_SECONDS,
        clock: Callable[[], datetime] = _now,
        read_only: bool = False,
    ) -> None:
        self._database = SQLiteDatabase(
            path,
            busy_timeout_seconds=busy_timeout_seconds,
            label="agent database",
            read_only=read_only,
        )
        self._clock = clock
        if not read_only:
            self._database.prepare()

    @property
    def path(self) -> Path:
        return self._database.path

    def preview(self, scope: Scope, request: PruneRequest) -> PruneResult:
        with self._database.transaction(write=False) as connection:
            _check_version(self._database, connection)
            return _count(connection, scope, request)

    def prune(
        self,
        scope: Scope,
        request: PruneRequest,
        *,
        actor: str,
        confirmation: str,
        limit: int = DEFAULT_PRUNE_BATCH,
        cursor: int = 0,
        events_cursor: int = 0,
        shown: PruneResult | None = None,
        most_tasks: int | None = None,
    ) -> PruneResult:
        if not 1 <= limit <= MAX_PRUNE_BATCH:
            raise StorageError(f"one write of a prune removes 1 to {MAX_PRUNE_BATCH} tasks")
        if most_tasks is not None and most_tasks < 0:
            raise StorageError("a prune can't be allowed fewer than no tasks")
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            kept_chain = kept_latest = 0
            if shown is not None:
                # Once, under the lock, for the first batch: is what would
                # go now still what the person was shown?
                found = _count(connection, scope, request)
                _refuse_more_than_shown(found, shown)
                kept_chain, kept_latest = found.kept_chain, found.kept_latest
            events = runs = keys = skipped = 0
            statuses: dict[str, int] = {}
            more = beyond = False
            old_events: list[tuple[object, ...]] = []
            if request.events_before is not None and events_cursor < CURSOR_END:
                old_events = connection.execute(
                    _SQL_TASKS_WITH_OLD_EVENTS,
                    (
                        *_old(scope, request.events_before, request.agent_id),
                        events_cursor,
                        limit + 1,
                    ),
                ).fetchall()
                if len(old_events) <= limit:
                    # Nothing after these: the next batch does not look.
                    events_cursor = CURSOR_END
            if old_events:
                # A batch of events and nothing else. The tasks, if any were
                # asked for, are the batches after it.
                for task_id, queue_seq in old_events[:limit]:
                    one = (*key, task_id)
                    events += connection.execute(_SQL_DELETE_TASK_EVENTS, (*one, *one)).rowcount
                    if events_cursor < CURSOR_END:
                        events_cursor = int(str(queue_seq))
                more = events_cursor < CURSOR_END or request.tasks_before is not None
            elif request.tasks_before is not None:
                allowed = limit if most_tasks is None else min(limit, most_tasks)
                rows = connection.execute(
                    _SQL_CANDIDATES,
                    (*_old(scope, request.tasks_before, request.agent_id), cursor, allowed + 1),
                ).fetchall()
                more, rows = len(rows) > allowed, rows[:allowed]
                # More could go, and what was shown is used up: it stays.
                beyond = more and most_tasks is not None and most_tasks <= limit
                for task_id, agent_id, status, dedupe_key, queue_seq in rows:
                    cursor = int(str(queue_seq))
                    one = (*key, task_id)
                    try:
                        with self._database.step(connection):
                            gone_events = connection.execute(
                                _SQL_DELETE_TASK_EVENTS, (*one, *one)
                            ).rowcount
                            gone_runs = connection.execute(
                                _SQL_DELETE_TASK_RUNS, (*one, *one)
                            ).rowcount
                            if schema_version(connection) >= _EFFECTS_VERSION:
                                connection.execute(_SQL_DELETE_TASK_EFFECTS, (*one, *one))
                            if dedupe_key:
                                connection.execute(
                                    _SQL_KEEP_KEY,
                                    (*key, agent_id, dedupe_key, task_id, _stamp(now)),
                                )
                            if connection.execute(_SQL_DELETE_TASK, one).rowcount != 1:
                                # It was over when it was chosen, under this
                                # lock. Whatever this is, the task stays whole.
                                raise StorageError(f"task {task_id} was not removed")
                    except StorageError:
                        skipped += 1
                        continue
                    events += gone_events
                    runs += gone_runs
                    keys += 1 if dedupe_key else 0
                    statuses[str(status)] = statuses.get(str(status), 0) + 1
            result = PruneResult(
                tasks=sum(statuses.values()),
                by_status=tuple(sorted(statuses.items())),
                runs=runs,
                events=events,
                kept_chain=kept_chain,
                kept_latest=kept_latest,
                keys=keys,
                skipped=skipped,
                more=more and not beyond,
                cursor=cursor,
                events_cursor=events_cursor,
                beyond=beyond,
            )
            if not result.empty:
                # Counts and moments. Never an ID's text, an objective or an
                # answer: the log is forever, and this is what was removed.
                append_record(
                    connection,
                    scope,
                    _entry(result, request, actor=actor, confirmation=confirmation),
                    now,
                )
            return result


def _refuse_more_than_shown(found: PruneResult, shown: PruneResult) -> None:
    """A person confirmed ``shown``. If more would go now, nothing goes.

    Less is fine (a failed task was retried in between): a confirmation of
    a hundred covers ninety. More is not, whatever the reason: a chain that
    ended, or a schedule that moved on, released tasks that were kept back
    when the person looked.
    """
    for what, now, then in (
        ("task(s)", found.tasks, shown.tasks),
        ("run(s)", found.runs, shown.runs),
        ("stored event(s)", found.events, shown.events),
    ):
        if now > then:
            raise StorageError(
                f"{now} {what} would be removed now, and {then} were shown: something "
                "changed in between (a trigger chain ended, or a schedule moved on to a "
                "newer task). Nothing was removed. Run the command again to see what "
                "would go now"
            )


def has_prunable_tables(path: Path) -> bool:
    """Whether the database at ``path`` exists and has an agent's tasks in
    it. Changes nothing."""
    if not path.is_file():
        return False
    database = SQLiteDatabase(path, label="agent database", read_only=True)
    with database.transaction(write=False) as connection:
        return connection.execute(_SQL_TABLE_EXISTS, ("agent_tasks",)).fetchone() is not None


def _check_version(database: SQLiteDatabase, connection: Connection) -> None:
    """A look reads the file as it is, so it has to be a file this module's
    statements were written for."""
    if not database.read_only:
        return
    version = schema_version(connection)
    if version > LATEST_VERSION:
        raise StorageError(
            f"the agent database at {database.path} has schema version {version}, and this "
            f"VANTHOR only knows versions up to {LATEST_VERSION}: upgrade VANTHOR to use it"
        )
    if version < OLDEST_PRUNABLE_VERSION:
        raise StorageError(
            f"the agent database at {database.path} has schema version {version}, from before "
            "runs stored their events, and a prune can't be worked out for it as it is. A "
            "command that changes something brings it up to date, for example "
            "`vanthor agents run-due`"
        )


def _old(scope: Scope, before: datetime | None, agent_id: str | None) -> tuple[object, ...]:
    """The parameters of ``_OLD``. No moment: NULL, and nothing is before it."""
    return (
        scope.user_id,
        scope.workspace_id,
        None if before is None else _stamp(before),
        agent_id,
        agent_id,
    )


def _count(connection: Connection, scope: Scope, request: PruneRequest) -> PruneResult:
    key = (scope.user_id, scope.workspace_id)
    tasks = _old(scope, request.tasks_before, request.agent_id)
    events = _old(scope, request.events_before, request.agent_id)
    statuses: dict[str, int] = {}
    keys = 0
    for status, count, keyed in connection.execute(_SQL_COUNT_TASKS, tasks).fetchall():
        statuses[str(status)] = int(count)
        keys += int(keyed or 0)
    (runs,) = connection.execute(_SQL_COUNT_RUNS, (*key, *tasks)).fetchone()
    (gone_events,) = connection.execute(_SQL_COUNT_EVENTS, (*key, *tasks, *events)).fetchone()
    (chain,) = connection.execute(_SQL_COUNT_KEPT_CHAIN, tasks).fetchone()
    (newest,) = connection.execute(_SQL_COUNT_KEPT_NEWEST, tasks).fetchone()
    return PruneResult(
        tasks=sum(statuses.values()),
        by_status=tuple(sorted(statuses.items())),
        runs=int(runs),
        events=int(gone_events),
        kept_chain=int(chain),
        kept_latest=int(newest),
        keys=keys,
    )


def _entry(
    result: PruneResult, request: PruneRequest, *, actor: str, confirmation: str
) -> AuditEntry:
    try:
        return AuditEntry(
            type=RETENTION_PRUNED,
            actor=actor,
            data={
                "tasks": result.tasks,
                "by_status": dict(result.by_status),
                "runs": result.runs,
                "events": result.events,
                "keys_kept": result.keys,
                "skipped": result.skipped,
                "tasks_before": (
                    None if request.tasks_before is None else _stamp(request.tasks_before)
                ),
                "events_before": (
                    None if request.events_before is None else _stamp(request.events_before)
                ),
                "agent": request.agent_id,
                "confirmation": confirmation,
            },
        )
    except ValueError as exc:
        # No record, no removal.
        raise StorageError("this prune can't be described in one audit record") from exc
