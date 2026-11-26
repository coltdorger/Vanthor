"""The SQLite schedule store (ADR-0020, slice 2).

Schedules live in the same file as the agents and the queue (migration 8 in
:mod:`vanthor.memory.sqlite`), under the same connection rules: one
connection per operation, explicit transactions, bound parameters only, the
scope in every key and every statement.

What is specific to this store:

* **A firing is materialised under the write lock.**
  :meth:`SQLiteScheduleStore.fire_due` begins with ``BEGIN IMMEDIATE``, reads
  the schedules whose moment has come, and for each one inserts the task,
  appends the audit record and moves ``next_fire_at`` forward, all before the
  lock is given up. A second worker is served afterwards and finds nothing
  due. This is the claim's idea again (a check and an action are only safe
  inside one lock), applied to "is a task owed?".
* **The database refuses a second task for one firing.** The unique index
  ``agent_tasks_one_per_firing`` on (schedule, moment) does not depend on
  the code above being right.
* **A task is created by the function that creates every task**
  (:func:`vanthor.memory.sqlite_agents.insert_task`), so a scheduled task has
  the same row, the same queue position rules and the same audit record as
  one a person queued.
* **Rows are untrusted when read back.** A stored schedule that does not
  parse is a storage error, never a guess at what was meant.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError

from vanthor.core.errors import StorageError
from vanthor.memory.agents import MAX_ATTEMPTS
from vanthor.memory.audit import SCHEDULE_CHANGED, SCHEDULE_CREATED, AuditEntry
from vanthor.memory.schedules import (
    Firing,
    MissedPolicy,
    ScheduleRecord,
    ScheduleSpec,
    ScheduleStatus,
    ScheduleSyntaxError,
    due_at,
    parse_schedule,
)
from vanthor.memory.sqlite import DEFAULT_BUSY_TIMEOUT_SECONDS, Connection, SQLiteDatabase
from vanthor.memory.sqlite_agents import (
    _existing,
    _get_agent,
    _get_task,
    _moment,
    _optional_moment,
    _stamp,
    check_objective,
    insert_task,
)
from vanthor.memory.sqlite_security import append_record
from vanthor.memory.store import IDENTIFIER_PATTERN, Scope

# Who the audit log names for a task a firing queued. Like ``worker`` and
# ``runtime`` it is the harness speaking: a person stored the schedule (that
# is its own record), and the schedule queued the task.
SCHEDULE_ACTOR = "schedule"
DEFAULT_MISSED: MissedPolicy = "once"
_UNFINISHED = frozenset({"queued", "running"})

_SQL_TABLE_EXISTS = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?"
_SQL_SCHEDULE_COLUMNS = (
    "id, agent_id, spec, objective, status, missed, max_attempts, next_fire_at, last_fired_at, "
    "last_task_id, fired, passed_over, revision, created_at, updated_at"
)
_SQL_GET_SCHEDULE = (
    f"SELECT {_SQL_SCHEDULE_COLUMNS} FROM agent_schedules "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND id = ?"
)
_SQL_LIST_SCHEDULES = (
    f"SELECT {_SQL_SCHEDULE_COLUMNS} FROM agent_schedules "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND (? IS NULL OR agent_id = ?) ORDER BY id"
)
# Whose moment has come: an enabled schedule of an agent a person has not
# disabled. A disabled agent's schedule queues nothing, so nothing piles up
# behind it while it is off.
_SQL_DUE_SCHEDULES = (
    f"SELECT {_SQL_SCHEDULE_COLUMNS} FROM agent_schedules "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND status = 'enabled' AND next_fire_at <= ? "
    "AND (? IS NULL OR agent_id = ?) AND agent_id IN ("
    "SELECT id FROM agents WHERE user_id = ? AND workspace_id = ? AND status = 'enabled') "
    "ORDER BY next_fire_at, id"
)
_SQL_INSERT_SCHEDULE = (
    "INSERT INTO agent_schedules (user_id, workspace_id, id, agent_id, spec, objective, status, "
    "missed, max_attempts, next_fire_at, revision, created_at, updated_at) "
    "VALUES (?, ?, ?, ?, ?, ?, 'enabled', ?, ?, ?, ?, ?, ?)"
)
_SQL_UPDATE_SCHEDULE = (
    "UPDATE agent_schedules SET spec = ?, objective = ?, status = ?, max_attempts = ?, "
    "next_fire_at = ?, revision = ?, updated_at = ? "
    "WHERE user_id = ? AND workspace_id = ? AND id = ? AND revision = ?"
)
# A firing moves the schedule on only from the moment it was read at: the
# statement names what it expects to find, like every write to a claim.
_SQL_ADVANCE_SCHEDULE = (
    "UPDATE agent_schedules SET next_fire_at = ?, last_fired_at = ?, last_task_id = ?, "
    "fired = fired + 1, passed_over = passed_over + ?, updated_at = ? "
    "WHERE user_id = ? AND workspace_id = ? AND id = ? AND status = 'enabled' "
    "AND next_fire_at = ?"
)


def _now() -> datetime:
    return datetime.now(UTC)


def objective_hash(objective: str) -> str:
    """SHA-256 of a schedule's objective. What its audit records hold in
    place of the text: enough to see that it changed, and to check a text
    someone shows you against the log."""
    return hashlib.sha256(objective.encode("utf-8")).hexdigest()


class SQLiteScheduleStore:
    """A :class:`~vanthor.memory.schedules.ScheduleStore` in the SQLite file
    the agents and the queue are in.

    Creating the store creates the file (and its directory) if needed and
    brings the schema up to date. It never keeps a connection open.
    """

    def __init__(
        self,
        path: Path,
        *,
        busy_timeout_seconds: float = DEFAULT_BUSY_TIMEOUT_SECONDS,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        self._database = SQLiteDatabase(
            path, busy_timeout_seconds=busy_timeout_seconds, label="agent database"
        )
        self._clock = clock
        self._database.prepare()

    @property
    def path(self) -> Path:
        return self._database.path

    def get_schedule(self, scope: Scope, schedule_id: str) -> ScheduleRecord | None:
        with self._database.transaction(write=False) as connection:
            return _get_schedule(connection, scope, schedule_id)

    def list_schedules(
        self, scope: Scope, *, agent_id: str | None = None
    ) -> tuple[ScheduleRecord, ...]:
        with self._database.transaction(write=False) as connection:
            rows = connection.execute(
                _SQL_LIST_SCHEDULES, (scope.user_id, scope.workspace_id, agent_id, agent_id)
            ).fetchall()
        return tuple(_schedule_record(scope, row) for row in rows)

    def create_schedule(
        self,
        scope: Scope,
        schedule_id: str,
        *,
        agent_id: str,
        spec: ScheduleSpec,
        objective: str,
        max_attempts: int | None = None,
        start_now: bool = False,
        actor: str,
        confirmation: str,
    ) -> ScheduleRecord:
        if re.fullmatch(IDENTIFIER_PATTERN, schedule_id) is None:
            raise StorageError(
                "a schedule ID must be 1 to 64 letters, digits, dots, dashes or underscores, "
                "and start with a letter or a digit"
            )
        check_objective(objective)
        _check_attempts(max_attempts)
        with self._database.transaction(write=True) as connection:
            if _get_schedule(connection, scope, schedule_id) is not None:
                # Like an agent's: the tasks it queued name it.
                raise StorageError(
                    f"there already is a schedule {schedule_id} for {scope}: a schedule's ID "
                    "is never reused"
                )
            if _get_agent(connection, scope, agent_id) is None:
                raise StorageError(f"there is no agent {agent_id} for {scope}")
            now = self._clock()
            # The first moment of the grid that is still to come. Or now:
            # then the next worker to look queues one task straight away,
            # and the grid takes over after it.
            first = now if start_now else spec.following(now)
            connection.execute(
                _SQL_INSERT_SCHEDULE,
                (
                    scope.user_id,
                    scope.workspace_id,
                    schedule_id,
                    agent_id,
                    spec.text,
                    objective,
                    DEFAULT_MISSED,
                    max_attempts,
                    _stamp(first),
                    uuid.uuid4().hex,
                    _stamp(now),
                    _stamp(now),
                ),
            )
            created = _existing_schedule(connection, scope, schedule_id)
            append_record(
                connection,
                scope,
                _schedule_entry(SCHEDULE_CREATED, actor, created, confirmation),
                now,
            )
            return created

    def update_schedule(
        self,
        scope: Scope,
        schedule_id: str,
        *,
        expected_revision: str,
        spec: ScheduleSpec | None = None,
        objective: str | None = None,
        max_attempts: int | None = None,
        status: ScheduleStatus | None = None,
        actor: str,
        confirmation: str,
    ) -> ScheduleRecord:
        if objective is not None:
            check_objective(objective)
        _check_attempts(max_attempts)
        with self._database.transaction(write=True) as connection:
            existing = _get_schedule(connection, scope, schedule_id)
            if existing is None:
                raise StorageError(f"there is no schedule {schedule_id} for {scope}")
            if existing.revision != expected_revision:
                raise StorageError(
                    f"schedule {schedule_id} was changed by another command in the meantime: "
                    "nothing was written, run the command again"
                )
            now = self._clock()
            new_spec = existing.spec if spec is None else spec
            new_status = existing.status if status is None else status
            # A new timing, and being switched on again, start from the next
            # moment of the grid. What went by under the old timing, or
            # while the schedule was off, is not owed: a person turned it
            # off so that it would not run.
            restart = new_spec != existing.spec or (
                new_status == "enabled" and existing.status == "disabled"
            )
            connection.execute(
                _SQL_UPDATE_SCHEDULE,
                (
                    new_spec.text,
                    existing.objective if objective is None else objective,
                    new_status,
                    existing.max_attempts if max_attempts is None else max_attempts,
                    _stamp(new_spec.following(now) if restart else existing.next_fire_at),
                    uuid.uuid4().hex,
                    _stamp(now),
                    scope.user_id,
                    scope.workspace_id,
                    schedule_id,
                    expected_revision,
                ),
            )
            updated = _existing_schedule(connection, scope, schedule_id)
            append_record(
                connection,
                scope,
                _schedule_entry(SCHEDULE_CHANGED, actor, updated, confirmation),
                now,
            )
            return updated

    def fire_due(self, scope: Scope, *, agent_id: str | None = None) -> tuple[Firing, ...]:
        key = (scope.user_id, scope.workspace_id)
        firings: list[Firing] = []
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            rows = connection.execute(
                _SQL_DUE_SCHEDULES, (*key, _stamp(now), agent_id, agent_id, *key)
            ).fetchall()
            for row in rows:
                schedule = _schedule_record(scope, row)
                due = due_at(schedule.spec, schedule.next_fire_at, now)
                agent = _get_agent(connection, scope, schedule.agent_id)
                if due is None or agent is None:  # pragma: no cover - selected as due, above
                    continue
                if schedule.last_task_id:
                    previous = _get_task(connection, scope, schedule.last_task_id)
                    if previous is not None and previous.status in _UNFINISHED:
                        # Never behind itself. The moment stays due, and the
                        # firings that go by meanwhile are missed ones: one
                        # task for all of them, once this task is over.
                        continue
                # One task, for the latest firing that is due, however many
                # went by (the ``once`` policy, and the only one there is).
                task_id = insert_task(
                    connection,
                    scope,
                    agent,
                    schedule.objective,
                    now=now,
                    actor=SCHEDULE_ACTOR,
                    max_attempts=schedule.max_attempts,
                    schedule_id=schedule.id,
                    scheduled_for=due.scheduled_for,
                    missed=due.missed,
                )
                moved = connection.execute(
                    _SQL_ADVANCE_SCHEDULE,
                    (
                        _stamp(due.next_fire_at),
                        _stamp(due.scheduled_for),
                        task_id,
                        due.missed,
                        _stamp(now),
                        *key,
                        schedule.id,
                        _stamp(schedule.next_fire_at),
                    ),
                )
                if moved.rowcount != 1:  # pragma: no cover - read under this write lock
                    raise StorageError(
                        f"schedule {schedule.id} changed while it was being fired: "
                        "nothing was queued"
                    )
                firings.append(
                    Firing(
                        schedule_id=schedule.id,
                        agent_id=agent.id,
                        scheduled_for=due.scheduled_for,
                        missed=due.missed,
                        task=_existing(connection, scope, task_id),
                    )
                )
        return tuple(firings)


def has_schedule_table(path: Path) -> bool:
    """Whether the database at ``path`` exists and has the schedules' table.
    Changes nothing: a reader treats a missing or older database as empty."""
    if not path.is_file():
        return False
    database = SQLiteDatabase(path, label="agent database")
    with database.transaction(write=False) as connection:
        return connection.execute(_SQL_TABLE_EXISTS, ("agent_schedules",)).fetchone() is not None


def _check_attempts(max_attempts: int | None) -> None:
    if max_attempts is not None and not 1 <= max_attempts <= MAX_ATTEMPTS:
        raise StorageError(f"a task may have 1 to {MAX_ATTEMPTS} attempts")


def _schedule_entry(
    type_: str, actor: str, schedule: ScheduleRecord, confirmation: str
) -> AuditEntry:
    """The record of what a person decided about a schedule: for which
    agent, when, and the hash of what it asks for. Never the objective."""
    return AuditEntry(
        type=type_,
        actor=actor,
        data={
            "schedule": schedule.id,
            "agent": schedule.agent_id,
            "when": schedule.spec.text,
            "status": schedule.status,
            "missed": schedule.missed,
            "max_attempts": schedule.max_attempts,
            "next_fire_at": _stamp(schedule.next_fire_at),
            "objective_sha256": objective_hash(schedule.objective),
            "confirmation": confirmation,
        },
    )


def _get_schedule(connection: Connection, scope: Scope, schedule_id: str) -> ScheduleRecord | None:
    row = connection.execute(
        _SQL_GET_SCHEDULE, (scope.user_id, scope.workspace_id, schedule_id)
    ).fetchone()
    return None if row is None else _schedule_record(scope, row)


def _existing_schedule(connection: Connection, scope: Scope, schedule_id: str) -> ScheduleRecord:
    schedule = _get_schedule(connection, scope, schedule_id)
    if schedule is None:  # pragma: no cover - written in this transaction
        raise StorageError(f"schedule {schedule_id} disappeared while it was being stored")
    return schedule


def _schedule_record(scope: Scope, row: tuple[object, ...]) -> ScheduleRecord:
    what = f"the stored schedule {row[0]}"
    try:
        return ScheduleRecord(
            id=str(row[0]),
            scope=scope,
            agent_id=str(row[1]),
            spec=parse_schedule(str(row[2])),
            objective=str(row[3]),
            status=row[4],  # type: ignore[arg-type]  # validated by the model
            missed=row[5],  # type: ignore[arg-type]
            max_attempts=row[6],  # type: ignore[arg-type]
            next_fire_at=_moment(row[7], what),
            last_fired_at=_optional_moment(row[8], what),
            last_task_id=str(row[9]),
            fired=row[10],  # type: ignore[arg-type]
            passed_over=row[11],  # type: ignore[arg-type]
            revision=str(row[12]),
            created_at=_moment(row[13], what),
            updated_at=_moment(row[14], what),
        )
    except (ValidationError, ScheduleSyntaxError) as exc:
        raise StorageError(f"{what} is not valid and can't be used") from exc
