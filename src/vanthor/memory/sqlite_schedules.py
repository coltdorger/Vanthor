"""The SQLite schedule store (ADR-0020, slice 2).

Schedules live in the same file as the agents and the queue (migration 8 in
:mod:`vanthor.memory.sqlite`), under the same connection rules: one
connection per operation, explicit transactions, bound parameters only, the
scope in every key and every statement.

What is specific to this store:

* **A firing is materialised under the write lock.**
  :meth:`SQLiteScheduleStore.fire_due` begins with ``BEGIN IMMEDIATE``, reads
  the enabled schedules, and for each one whose moment has come inserts the
  task, appends the audit record and moves ``next_fire_at`` forward, all
  before the lock is given up. A second worker is served afterwards and finds
  nothing due. This is the claim's idea again (a check and an action are only
  safe inside one lock), applied to "is a task owed?".
* **Each schedule is a step of its own in that transaction** (a savepoint,
  :meth:`~vanthor.memory.sqlite.SQLiteDatabase.step`). A row that does not
  parse, or a write the database refuses, undoes that schedule's step and
  nothing else, and is reported as a notice. Before this, one bad row failed
  the whole look, every time, for every schedule of the workspace.
* **A task that already exists for a firing means the firing happened.** The
  schedule is moved on and nothing else is written. The unique index would
  refuse the second task anyway; asking first is what keeps that refusal
  from being an error that comes back at every look.
* **The database refuses a second task for one firing.** The unique index
  ``agent_tasks_one_per_firing`` on (schedule, moment) does not depend on
  the code above being right.
* **A task is created by the function that creates every task**
  (:func:`vanthor.memory.sqlite_agents.insert_task`), so a scheduled task has
  the same row, the same queue position rules and the same audit record as
  one a person queued.
* **Rows are untrusted when read back.** A stored schedule that does not
  parse is a storage error, never a guess at what was meant. It can still be
  listed (:meth:`SQLiteScheduleStore.list_stored`) and switched off by its ID
  (:meth:`SQLiteScheduleStore.disable_schedule`), so that a person can find
  it and silence it without opening the database by hand.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import ValidationError

from vanthor.core.errors import StorageError
from vanthor.memory.agents import COMPLETED, MAX_ATTEMPTS, MAX_OBJECTIVE_CHARS
from vanthor.memory.audit import (
    SCHEDULE_AUTO_DISABLED,
    SCHEDULE_CHANGED,
    SCHEDULE_CREATED,
    SCHEDULE_REALIGNED,
    AuditEntry,
    arguments_digest,
)
from vanthor.memory.schedules import (
    MAX_CONSECUTIVE_FAILURES,
    MAX_SPEC_CHARS,
    REALIGN_MARGIN_SECONDS,
    Firing,
    InvalidSchedule,
    Look,
    MissedPolicy,
    ScheduleNotice,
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
    read_task,
    readable_version,
)
from vanthor.memory.sqlite_security import append_record
from vanthor.memory.store import IDENTIFIER_PATTERN, Scope

# Who the audit log names for a task a firing queued. Like ``worker`` and
# ``runtime`` it is the harness speaking: a person stored the schedule (that
# is its own record), and the schedule queued the task.
SCHEDULE_ACTOR = "schedule"
DEFAULT_MISSED: MissedPolicy = "once"
_UNFINISHED = frozenset({"queued", "running"})
# What a person's own switching off is recorded as: nothing was asked.
NOT_REQUIRED = "not_required"

_SQL_TABLE_EXISTS = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?"
_SQL_SCHEDULE_COLUMNS = (
    "id, agent_id, spec, objective, status, missed, max_attempts, next_fire_at, last_fired_at, "
    "last_task_id, fired, passed_over, consecutive_failures, counted_task_id, disabled_reason, "
    "revision, created_at, updated_at"
)
_SQL_GET_SCHEDULE = (
    f"SELECT {_SQL_SCHEDULE_COLUMNS} FROM agent_schedules "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND id = ?"
)
_SQL_LIST_SCHEDULES = (
    f"SELECT {_SQL_SCHEDULE_COLUMNS} FROM agent_schedules "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND (? IS NULL OR agent_id = ?) ORDER BY id"
)
# What a look reads: every enabled schedule of an agent a person has not
# disabled, the ones that are not due as well (a look also counts how a
# schedule's last task ended, and notices a next moment that is too far
# away). A disabled agent's schedule queues nothing, so nothing piles up
# behind it while it is off.
_SQL_LOOK_SCHEDULES = (
    f"SELECT {_SQL_SCHEDULE_COLUMNS} FROM agent_schedules "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND status = 'enabled' "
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
    "next_fire_at = ?, consecutive_failures = ?, disabled_reason = ?, revision = ?, "
    "updated_at = ? "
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
# Switching off needs nothing of the row but its key, so that it works for
# a row nothing else can read.
_SQL_DISABLE_SCHEDULE = (
    "UPDATE agent_schedules SET status = 'disabled', revision = ?, updated_at = ? "
    "WHERE user_id = ? AND workspace_id = ? AND id = ? AND status = 'enabled'"
)
# The harness switching one off, with its reason.
_SQL_AUTO_DISABLE_SCHEDULE = (
    "UPDATE agent_schedules SET status = 'disabled', disabled_reason = ?, revision = ?, "
    "updated_at = ? WHERE user_id = ? AND workspace_id = ? AND id = ? AND status = 'enabled'"
)
# How the schedule's last task ended, counted once: the task is named.
_SQL_COUNT_OUTCOME = (
    "UPDATE agent_schedules SET consecutive_failures = ?, counted_task_id = ?, updated_at = ? "
    "WHERE user_id = ? AND workspace_id = ? AND id = ?"
)
# Moving the next moment without a firing: a realignment, or a firing whose
# task is already there. From the moment it was read at, like an advance.
_SQL_MOVE_SCHEDULE = (
    "UPDATE agent_schedules SET next_fire_at = ?, updated_at = ? "
    "WHERE user_id = ? AND workspace_id = ? AND id = ? AND status = 'enabled' "
    "AND next_fire_at = ?"
)
_SQL_TASK_OF_FIRING = (
    "SELECT id FROM agent_tasks "
    "WHERE user_id = ? AND workspace_id = ? AND schedule_id = ? AND scheduled_for = ?"
)


def _now() -> datetime:
    return datetime.now(UTC)


def objective_hash(objective: str) -> str:
    """SHA-256 of a schedule's objective. What its audit records hold in
    place of the text when the store was given no key: enough to see that
    it changed, and to check a text someone shows you against the log."""
    return hashlib.sha256(objective.encode("utf-8")).hexdigest()


def objective_hmac(key: bytes, objective: str) -> str:
    """HMAC-SHA256 of a schedule's objective under the audit key: what its
    audit records hold when there is a key.

    An objective is often a short sentence, and a plain hash of a short
    sentence can be guessed by hashing candidates. With the key that is in
    the file next to the database, and not in the log, a copy of the log
    confirms nothing to someone who has no key (the reasoning of
    :func:`vanthor.memory.audit.arguments_digest`, which this is: the name
    in front keeps an objective's digest apart from that of a tool call
    with the same text).
    """
    return arguments_digest(key, {"schedule_objective": objective})


class SQLiteScheduleStore:
    """A :class:`~vanthor.memory.schedules.ScheduleStore` in the SQLite file
    the agents and the queue are in.

    Creating the store creates the file (and its directory) if needed and
    brings the schema up to date. It never keeps a connection open.

    ``read_only=True`` is the store of a command that only looks: it creates
    and migrates nothing, and its writing methods raise (ADR-0020, 11.7).
    The schedules' table is as slice 2 made it, so it is read as it is.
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

    def get_schedule(self, scope: Scope, schedule_id: str) -> ScheduleRecord | None:
        with self._database.transaction(write=False) as connection:
            readable_version(self._database, connection)
            return _get_schedule(connection, scope, schedule_id)

    def list_schedules(
        self, scope: Scope, *, agent_id: str | None = None
    ) -> tuple[ScheduleRecord, ...]:
        with self._database.transaction(write=False) as connection:
            readable_version(self._database, connection)
            rows = connection.execute(
                _SQL_LIST_SCHEDULES, (scope.user_id, scope.workspace_id, agent_id, agent_id)
            ).fetchall()
        return tuple(_schedule_record(scope, row) for row in rows)

    def list_stored(
        self, scope: Scope, *, agent_id: str | None = None
    ) -> tuple[ScheduleRecord | InvalidSchedule, ...]:
        with self._database.transaction(write=False) as connection:
            readable_version(self._database, connection)
            rows = connection.execute(
                _SQL_LIST_SCHEDULES, (scope.user_id, scope.workspace_id, agent_id, agent_id)
            ).fetchall()
        return tuple(_stored(scope, row) for row in rows)

    def first_firing(self, spec: ScheduleSpec) -> datetime:
        """When a schedule with this timing would first fire if it were
        stored now: the next moment of its grid, by this store's clock. For
        the preview a person confirms. Reads nothing."""
        return spec.following(self._clock())

    def due_now(self, scope: Scope, *, agent_id: str) -> tuple[ScheduleRecord, ...]:
        """The agent's enabled schedules that would queue a task if a worker
        looked now: their moment has come and no task of theirs is
        unfinished. Whether the agent is enabled is not asked: this is what
        a person is shown before enabling it. Changes nothing, and leaves
        out a row that is not valid (it queues nothing)."""
        with self._database.transaction(write=False) as connection:
            readable_version(self._database, connection)
            rows = connection.execute(
                _SQL_LIST_SCHEDULES, (scope.user_id, scope.workspace_id, agent_id, agent_id)
            ).fetchall()
            now = self._clock()
            return tuple(
                stored
                for stored in (_stored(scope, row) for row in rows)
                if isinstance(stored, ScheduleRecord)
                and stored.status == "enabled"
                and stored.next_fire_at <= now
                and not _unfinished(self._database, connection, scope, stored)
            )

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
        digest_key: bytes | None = None,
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
                _schedule_entry(SCHEDULE_CREATED, actor, created, confirmation, digest_key),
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
        digest_key: bytes | None = None,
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
            # A schedule a person leaves enabled, or switches on, starts
            # with no failures counted: they looked at it and decided it
            # should run. While it stays off, the count and the reason it
            # was switched off stay too, to be read.
            on = new_status == "enabled"
            connection.execute(
                _SQL_UPDATE_SCHEDULE,
                (
                    new_spec.text,
                    existing.objective if objective is None else objective,
                    new_status,
                    existing.max_attempts if max_attempts is None else max_attempts,
                    _stamp(new_spec.following(now) if restart else existing.next_fire_at),
                    0 if on else existing.consecutive_failures,
                    "" if on else existing.disabled_reason,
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
                _schedule_entry(SCHEDULE_CHANGED, actor, updated, confirmation, digest_key),
                now,
            )
            return updated

    def disable_schedule(
        self, scope: Scope, schedule_id: str, *, actor: str, digest_key: bytes | None = None
    ) -> bool:
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=True) as connection:
            row = connection.execute(_SQL_GET_SCHEDULE, (*key, schedule_id)).fetchone()
            if row is None:
                raise StorageError(f"there is no schedule {schedule_id} for {scope}")
            now = self._clock()
            changed = connection.execute(
                _SQL_DISABLE_SCHEDULE, (uuid.uuid4().hex, _stamp(now), *key, schedule_id)
            )
            if changed.rowcount != 1:
                return False
            row = connection.execute(_SQL_GET_SCHEDULE, (*key, schedule_id)).fetchone()
            stored = _stored(scope, row)
            if isinstance(stored, ScheduleRecord):
                # Switching off changes nothing about the objective, so
                # without a key its record goes without a digest: a plain
                # hash is not written just because the key could not be read.
                entry = _schedule_entry(
                    SCHEDULE_CHANGED,
                    actor,
                    stored,
                    NOT_REQUIRED,
                    digest_key,
                    plain_without_key=False,
                )
            else:
                # Nothing of the row is trusted, so nothing of it is
                # recorded but which one it was, and that it was not valid.
                entry = AuditEntry(
                    type=SCHEDULE_CHANGED,
                    actor=actor,
                    data={
                        "schedule": schedule_id,
                        "status": "disabled",
                        "valid": False,
                        "confirmation": NOT_REQUIRED,
                    },
                )
            append_record(connection, scope, entry, now)
            return True

    def fire_due(self, scope: Scope, *, agent_id: str | None = None) -> Look:
        key = (scope.user_id, scope.workspace_id)
        firings: list[Firing] = []
        notices: list[ScheduleNotice] = []
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            rows = connection.execute(
                _SQL_LOOK_SCHEDULES, (*key, agent_id, agent_id, *key)
            ).fetchall()
            for row in rows:
                schedule_id = str(row[0])
                # Each schedule is a step of its own: whatever goes wrong
                # with this one is undone and reported, and the next one is
                # still looked at.
                try:
                    with self._database.step(connection):
                        schedule = _schedule_record(scope, row)
                        notice = _count_last_task(connection, scope, schedule, now)
                        if notice is None:
                            notice = _realign(connection, scope, schedule, now)
                        if notice is not None:
                            # Switched off, or moved to a moment still to come:
                            # either way nothing is due.
                            notices.append(notice)
                            continue
                        due = due_at(schedule.spec, schedule.next_fire_at, now)
                        agent = _get_agent(connection, scope, schedule.agent_id)
                        if due is None:
                            continue
                        if agent is None:  # pragma: no cover - selected with its agent, above
                            continue
                        if _unfinished(self._database, connection, scope, schedule):
                            # Never behind itself. The moment stays due, and
                            # the firings that go by meanwhile are missed
                            # ones: one task for all of them, once this task
                            # is over.
                            continue
                        moment = (
                            _stamp(due.next_fire_at),
                            _stamp(now),
                            *key,
                            schedule.id,
                            _stamp(schedule.next_fire_at),
                        )
                        if (
                            connection.execute(
                                _SQL_TASK_OF_FIRING,
                                (*key, schedule.id, _stamp(due.scheduled_for)),
                            ).fetchone()
                            is not None
                        ):
                            # This firing has its task already: the clock was
                            # set back after it, or the schedule was switched
                            # off and on inside one period. It happened. The
                            # schedule moves on, and nothing else is written.
                            connection.execute(_SQL_MOVE_SCHEDULE, moment)
                            continue
                        # One task, for the latest firing that is due, however
                        # many went by (the ``once`` policy, the only one).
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
                except StorageError as exc:
                    notices.append(
                        ScheduleNotice(
                            schedule_id=schedule_id,
                            kind="failed",
                            message=(
                                f"schedule {schedule_id} could not be fired and nothing was "
                                f"queued for it: {exc.message}. `vanthor agents schedule disable "
                                f"{schedule_id}` keeps it from being tried"
                            ),
                        )
                    )
        return Look(firings=tuple(firings), notices=tuple(notices))


def _unfinished(
    database: SQLiteDatabase, connection: Connection, scope: Scope, schedule: ScheduleRecord
) -> bool:
    if not schedule.last_task_id:
        return False
    # Also asked by a look (``due_now``), which reads the tasks at the
    # schema version the database has.
    previous = read_task(database, connection, scope, schedule.last_task_id)
    return previous is not None and previous.status in _UNFINISHED


def _count_last_task(
    connection: Connection, scope: Scope, schedule: ScheduleRecord, now: datetime
) -> ScheduleNotice | None:
    """Count how the schedule's last task ended, once, and switch the
    schedule off when too many have failed in a row. Returns the notice of
    that, or None.

    A task that completed starts the count again. One that failed adds to
    it: it used up its attempts, was handed back too often, or was abandoned
    by its worker with no attempt left. One a person cancelled does neither:
    that says nothing about whether the schedule works.
    """
    if not schedule.last_task_id or schedule.last_task_id == schedule.counted_task_id:
        return None
    previous = _get_task(connection, scope, schedule.last_task_id)
    if previous is not None and previous.status in _UNFINISHED:
        return None
    failures = schedule.consecutive_failures
    if previous is not None and previous.status == COMPLETED:
        failures = 0
    elif previous is not None and previous.status == "failed":
        failures += 1
    key = (scope.user_id, scope.workspace_id, schedule.id)
    connection.execute(_SQL_COUNT_OUTCOME, (failures, schedule.last_task_id, _stamp(now), *key))
    if failures < MAX_CONSECUTIVE_FAILURES:
        return None
    reason = (
        f"{failures} of its tasks failed one after the other (the last one was "
        f"{schedule.last_task_id})"
    )
    connection.execute(_SQL_AUTO_DISABLE_SCHEDULE, (reason, uuid.uuid4().hex, _stamp(now), *key))
    append_record(
        connection,
        scope,
        AuditEntry(
            type=SCHEDULE_AUTO_DISABLED,
            actor=SCHEDULE_ACTOR,
            data={
                "schedule": schedule.id,
                "agent": schedule.agent_id,
                "consecutive_failures": failures,
                "limit": MAX_CONSECUTIVE_FAILURES,
                "last_task": schedule.last_task_id,
            },
        ),
        now,
    )
    return ScheduleNotice(
        schedule_id=schedule.id,
        kind="auto_disabled",
        message=(
            f"schedule {schedule.id} was switched off: {reason}. It queues nothing until "
            f"`vanthor agents schedule enable {schedule.id}`, and `vanthor agents schedule "
            f"show {schedule.id}` shows it"
        ),
    )


def _realign(
    connection: Connection, scope: Scope, schedule: ScheduleRecord, now: datetime
) -> ScheduleNotice | None:
    """Put a next moment that is too far away back on the grid. Returns the
    notice of that, or None.

    Every write sets the next moment to the first one after "now", so it is
    never more than a period away. One that is was written under a clock
    that has been set back since, and would keep the schedule silent until
    that moment came: years, if the clock was years ahead.
    """
    reach = timedelta(seconds=schedule.spec.period_seconds + REALIGN_MARGIN_SECONDS)
    if schedule.next_fire_at <= now + reach:
        return None
    following = schedule.spec.following(now)
    connection.execute(
        _SQL_MOVE_SCHEDULE,
        (
            _stamp(following),
            _stamp(now),
            scope.user_id,
            scope.workspace_id,
            schedule.id,
            _stamp(schedule.next_fire_at),
        ),
    )
    append_record(
        connection,
        scope,
        AuditEntry(
            type=SCHEDULE_REALIGNED,
            actor=SCHEDULE_ACTOR,
            data={
                "schedule": schedule.id,
                "agent": schedule.agent_id,
                "when": schedule.spec.text,
                "from": _stamp(schedule.next_fire_at),
                "to": _stamp(following),
            },
        ),
        now,
    )
    return ScheduleNotice(
        schedule_id=schedule.id,
        kind="realigned",
        message=(
            f"schedule {schedule.id}'s next firing was set for "
            f"{schedule.next_fire_at:%Y-%m-%d %H:%M} UTC, further away than its timing "
            f"({schedule.spec.text}) can explain: the clock was wrong when that was written. "
            f"It is now {following:%Y-%m-%d %H:%M} UTC, and nothing is caught up"
        ),
    )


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
    type_: str,
    actor: str,
    schedule: ScheduleRecord,
    confirmation: str,
    digest_key: bytes | None = None,
    *,
    plain_without_key: bool = True,
) -> AuditEntry:
    """The record of what a person decided about a schedule: for which
    agent, when, and a digest of what it asks for. Never the objective.

    The digest is keyed when the caller has the audit key
    (``objective_hmac_sha256``), and a plain hash when it has none
    (``objective_sha256``). The name says which, so a reader of the log
    never compares one with the other. ``plain_without_key`` False: no
    digest at all without a key, for a record that does not need one.
    """
    digest: dict[str, str] = {}
    if digest_key is not None:
        digest = {"objective_hmac_sha256": objective_hmac(digest_key, schedule.objective)}
    elif plain_without_key:
        digest = {"objective_sha256": objective_hash(schedule.objective)}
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
            **digest,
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


def _stored(scope: Scope, row: tuple[object, ...]) -> ScheduleRecord | InvalidSchedule:
    """A row as a schedule, or as what is left of it when it is not one."""
    try:
        return _schedule_record(scope, row)
    except StorageError:
        return InvalidSchedule(
            id=str(row[0])[:64],
            agent_id=str(row[1])[:64],
            when=str(row[2])[: MAX_SPEC_CHARS * 2],
            status=str(row[4])[:16],
            objective=str(row[3])[:MAX_OBJECTIVE_CHARS],
        )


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
            consecutive_failures=row[12],  # type: ignore[arg-type]
            counted_task_id=str(row[13]),
            disabled_reason=str(row[14]),
            revision=str(row[15]),
            created_at=_moment(row[16], what),
            updated_at=_moment(row[17], what),
        )
    except (ValidationError, ScheduleSyntaxError) as exc:
        raise StorageError(f"{what} is not valid and can't be used") from exc
