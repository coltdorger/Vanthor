"""The SQLite trigger store (ADR-0020, slice 3).

Triggers live in the same file as the agents and the queue (migration 9 in
:mod:`vanthor.memory.sqlite`), under the same connection rules: one
connection per operation, explicit transactions, bound parameters only, the
scope in every key and every statement.

This store is what a person's commands use: it creates, changes and switches
off a trigger, each with its audit record in the same transaction. It does
not fire one. Firing is part of ending a task and is in
:func:`vanthor.memory.sqlite_agents.fire_triggers`, which reads the rows
this store writes.

What is specific to this store:

* **The bound on triggers per agent is checked under the write lock**, in
  the transaction that would make one more of them enabled, so two commands
  at once can't both take the last place.
* **Rows are untrusted when read back.** A stored trigger that does not
  validate is a storage error for everything that would act on it. It can
  still be listed (:meth:`SQLiteTriggerStore.list_stored`) and switched off
  by its ID (:meth:`SQLiteTriggerStore.disable_trigger`).
* **The audit record never holds the objective.** It holds a digest: keyed
  with the audit key when the caller has it, a plain SHA-256 otherwise, and
  the field's name says which.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from vanthor.core.errors import StorageError
from vanthor.memory.agents import MAX_ATTEMPTS, MAX_OBJECTIVE_CHARS, MAX_TRIGGERS_PER_SOURCE
from vanthor.memory.audit import TRIGGER_CHANGED, TRIGGER_CREATED, AuditEntry, arguments_digest
from vanthor.memory.sqlite import DEFAULT_BUSY_TIMEOUT_SECONDS, Connection, SQLiteDatabase
from vanthor.memory.sqlite_agents import (
    TRIGGER_COLUMNS,
    _get_agent,
    _stamp,
    check_objective,
    readable_version,
    trigger_record,
)
from vanthor.memory.sqlite_security import append_record
from vanthor.memory.store import IDENTIFIER_PATTERN, Scope
from vanthor.memory.triggers import (
    TRIGGER_ON,
    InvalidTrigger,
    TriggerOn,
    TriggerRecord,
    TriggerStatus,
)

# What a person's own switching off is recorded as: nothing was asked.
NOT_REQUIRED = "not_required"

_SQL_TABLE_EXISTS = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?"
_SQL_GET_TRIGGER = (
    f"SELECT {TRIGGER_COLUMNS} FROM agent_triggers "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND id = ?"
)
_SQL_LIST_TRIGGERS = (
    f"SELECT {TRIGGER_COLUMNS} FROM agent_triggers "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? "
    "AND (? IS NULL OR source_agent_id = ? OR target_agent_id = ?) ORDER BY id"
)
_SQL_COUNT_ENABLED = (
    "SELECT COUNT(*) FROM agent_triggers "
    "WHERE user_id = ? AND workspace_id = ? AND source_agent_id = ? AND status = 'enabled' "
    "AND id != ?"
)
_SQL_INSERT_TRIGGER = (
    "INSERT INTO agent_triggers (user_id, workspace_id, id, source_agent_id, on_status, "
    "target_agent_id, objective, status, max_attempts, revision, created_at, updated_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, 'enabled', ?, ?, ?, ?)"
)
_SQL_UPDATE_TRIGGER = (
    "UPDATE agent_triggers SET on_status = ?, objective = ?, status = ?, max_attempts = ?, "
    "revision = ?, updated_at = ? "
    "WHERE user_id = ? AND workspace_id = ? AND id = ? AND revision = ?"
)
# Switching off needs nothing of the row but its key, so that it works for a
# row nothing else can read.
_SQL_DISABLE_TRIGGER = (
    "UPDATE agent_triggers SET status = 'disabled', revision = ?, updated_at = ? "
    "WHERE user_id = ? AND workspace_id = ? AND id = ? AND status = 'enabled'"
)


def _now() -> datetime:
    return datetime.now(UTC)


def objective_hash(objective: str) -> str:
    """SHA-256 of a trigger's objective: what its audit records hold in
    place of the text when the store was given no key."""
    return hashlib.sha256(objective.encode("utf-8")).hexdigest()


def objective_hmac(key: bytes, objective: str) -> str:
    """HMAC-SHA256 of a trigger's objective under the audit key. A plain
    hash of a short sentence can be confirmed by guessing. The name in front
    keeps it apart from the digest of a schedule's objective, or of a tool
    call, with the same text."""
    return arguments_digest(key, {"trigger_objective": objective})


class SQLiteTriggerStore:
    """A :class:`~vanthor.memory.triggers.TriggerStore` in the SQLite file
    the agents and the queue are in.

    Creating the store creates the file (and its directory) if needed and
    brings the schema up to date. It never keeps a connection open.

    ``read_only=True`` is the store of a command that only looks: it creates
    and migrates nothing, and its writing methods raise (ADR-0020, 11.7).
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

    def get_trigger(self, scope: Scope, trigger_id: str) -> TriggerRecord | None:
        with self._database.transaction(write=False) as connection:
            readable_version(self._database, connection)
            return _get_trigger(connection, scope, trigger_id)

    def list_stored(
        self, scope: Scope, *, agent_id: str | None = None
    ) -> tuple[TriggerRecord | InvalidTrigger, ...]:
        with self._database.transaction(write=False) as connection:
            readable_version(self._database, connection)
            rows = connection.execute(
                _SQL_LIST_TRIGGERS,
                (scope.user_id, scope.workspace_id, agent_id, agent_id, agent_id),
            ).fetchall()
        return tuple(_stored(scope, row) for row in rows)

    def create_trigger(
        self,
        scope: Scope,
        trigger_id: str,
        *,
        source_agent_id: str,
        on: TriggerOn,
        target_agent_id: str,
        objective: str,
        max_attempts: int | None = None,
        actor: str,
        confirmation: str,
        digest_key: bytes | None = None,
    ) -> TriggerRecord:
        if re.fullmatch(IDENTIFIER_PATTERN, trigger_id) is None:
            raise StorageError(
                "a trigger ID must be 1 to 64 letters, digits, dots, dashes or underscores, "
                "and start with a letter or a digit"
            )
        check_objective(objective)
        _check(on, max_attempts)
        if source_agent_id == target_agent_id:
            raise StorageError(
                "a trigger can't queue a task for the agent that sets it off: running a task "
                "again is what a task's attempts are for"
            )
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=True) as connection:
            if connection.execute(_SQL_GET_TRIGGER, (*key, trigger_id)).fetchone() is not None:
                # Like an agent's: the tasks it queued name it.
                raise StorageError(
                    f"there already is a trigger {trigger_id} for {scope}: a trigger's ID is "
                    "never reused"
                )
            for agent_id in (source_agent_id, target_agent_id):
                if _get_agent(connection, scope, agent_id) is None:
                    raise StorageError(f"there is no agent {agent_id} for {scope}")
            _check_room(connection, scope, source_agent_id, trigger_id)
            now = self._clock()
            connection.execute(
                _SQL_INSERT_TRIGGER,
                (
                    *key,
                    trigger_id,
                    source_agent_id,
                    on,
                    target_agent_id,
                    objective,
                    max_attempts,
                    uuid.uuid4().hex,
                    _stamp(now),
                    _stamp(now),
                ),
            )
            created = _existing_trigger(connection, scope, trigger_id)
            append_record(
                connection,
                scope,
                _trigger_entry(TRIGGER_CREATED, actor, created, confirmation, digest_key),
                now,
            )
            return created

    def update_trigger(
        self,
        scope: Scope,
        trigger_id: str,
        *,
        expected_revision: str,
        on: TriggerOn | None = None,
        objective: str | None = None,
        max_attempts: int | None = None,
        status: TriggerStatus | None = None,
        actor: str,
        confirmation: str,
        digest_key: bytes | None = None,
    ) -> TriggerRecord:
        if objective is not None:
            check_objective(objective)
        _check(on, max_attempts)
        with self._database.transaction(write=True) as connection:
            existing = _get_trigger(connection, scope, trigger_id)
            if existing is None:
                raise StorageError(f"there is no trigger {trigger_id} for {scope}")
            if existing.revision != expected_revision:
                raise StorageError(
                    f"trigger {trigger_id} was changed by another command in the meantime: "
                    "nothing was written, run the command again"
                )
            new_status = existing.status if status is None else status
            if new_status == "enabled" and existing.status != "enabled":
                _check_room(connection, scope, existing.source_agent_id, trigger_id)
            now = self._clock()
            connection.execute(
                _SQL_UPDATE_TRIGGER,
                (
                    existing.on if on is None else on,
                    existing.objective if objective is None else objective,
                    new_status,
                    existing.max_attempts if max_attempts is None else max_attempts,
                    uuid.uuid4().hex,
                    _stamp(now),
                    scope.user_id,
                    scope.workspace_id,
                    trigger_id,
                    expected_revision,
                ),
            )
            updated = _existing_trigger(connection, scope, trigger_id)
            append_record(
                connection,
                scope,
                _trigger_entry(TRIGGER_CHANGED, actor, updated, confirmation, digest_key),
                now,
            )
            return updated

    def disable_trigger(
        self, scope: Scope, trigger_id: str, *, actor: str, digest_key: bytes | None = None
    ) -> bool:
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=True) as connection:
            row = connection.execute(_SQL_GET_TRIGGER, (*key, trigger_id)).fetchone()
            if row is None:
                raise StorageError(f"there is no trigger {trigger_id} for {scope}")
            now = self._clock()
            changed = connection.execute(
                _SQL_DISABLE_TRIGGER, (uuid.uuid4().hex, _stamp(now), *key, trigger_id)
            )
            if changed.rowcount != 1:
                return False
            row = connection.execute(_SQL_GET_TRIGGER, (*key, trigger_id)).fetchone()
            stored = _stored(scope, row)
            if isinstance(stored, TriggerRecord):
                # Switching off changes nothing about the objective, so
                # without a key its record goes without a digest.
                entry = _trigger_entry(
                    TRIGGER_CHANGED,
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
                    type=TRIGGER_CHANGED,
                    actor=actor,
                    data={
                        "trigger": trigger_id,
                        "status": "disabled",
                        "valid": False,
                        "confirmation": NOT_REQUIRED,
                    },
                )
            append_record(connection, scope, entry, now)
            return True


def has_trigger_table(path: Path) -> bool:
    """Whether the database at ``path`` exists and has the triggers' table.
    Changes nothing: a reader treats a missing or older database as empty."""
    if not path.is_file():
        return False
    database = SQLiteDatabase(path, label="agent database")
    with database.transaction(write=False) as connection:
        return connection.execute(_SQL_TABLE_EXISTS, ("agent_triggers",)).fetchone() is not None


def _check(on: str | None, max_attempts: int | None) -> None:
    if on is not None and on not in TRIGGER_ON:
        raise StorageError(f"a trigger is set off by one of: {', '.join(TRIGGER_ON)}")
    if max_attempts is not None and not 1 <= max_attempts <= MAX_ATTEMPTS:
        raise StorageError(f"a task may have 1 to {MAX_ATTEMPTS} attempts")


def _check_room(connection: Connection, scope: Scope, source_agent_id: str, but: str) -> None:
    """Refuse one more enabled trigger on an agent that has as many as it may."""
    (enabled,) = connection.execute(
        _SQL_COUNT_ENABLED, (scope.user_id, scope.workspace_id, source_agent_id, but)
    ).fetchone()
    if int(enabled) >= MAX_TRIGGERS_PER_SOURCE:
        raise StorageError(
            f"agent {source_agent_id} already has {MAX_TRIGGERS_PER_SOURCE} enabled triggers, "
            "and that is as many as one agent's tasks may set off: disable one first"
        )


def _trigger_entry(
    type_: str,
    actor: str,
    trigger: TriggerRecord,
    confirmation: str,
    digest_key: bytes | None = None,
    *,
    plain_without_key: bool = True,
) -> AuditEntry:
    """The record of what a person decided about a trigger: which agent sets
    it off and how, which agent it queues for, and a digest of what it asks
    for. Never the objective."""
    digest: dict[str, str] = {}
    if digest_key is not None:
        digest = {"objective_hmac_sha256": objective_hmac(digest_key, trigger.objective)}
    elif plain_without_key:
        digest = {"objective_sha256": objective_hash(trigger.objective)}
    return AuditEntry(
        type=type_,
        actor=actor,
        data={
            "trigger": trigger.id,
            "source": trigger.source_agent_id,
            "on": trigger.on,
            "agent": trigger.target_agent_id,
            "status": trigger.status,
            "max_attempts": trigger.max_attempts,
            **digest,
            "confirmation": confirmation,
        },
    )


def _get_trigger(connection: Connection, scope: Scope, trigger_id: str) -> TriggerRecord | None:
    row = connection.execute(
        _SQL_GET_TRIGGER, (scope.user_id, scope.workspace_id, trigger_id)
    ).fetchone()
    return None if row is None else trigger_record(scope, row)


def _existing_trigger(connection: Connection, scope: Scope, trigger_id: str) -> TriggerRecord:
    trigger = _get_trigger(connection, scope, trigger_id)
    if trigger is None:  # pragma: no cover - written in this transaction
        raise StorageError(f"trigger {trigger_id} disappeared while it was being stored")
    return trigger


def _stored(scope: Scope, row: tuple[object, ...]) -> TriggerRecord | InvalidTrigger:
    """A row as a trigger, or as what is left of it when it is not one."""
    try:
        return trigger_record(scope, row)
    except StorageError:
        return InvalidTrigger(
            id=str(row[0])[:64],
            source_agent_id=str(row[1])[:64],
            on=str(row[2])[:16],
            target_agent_id=str(row[3])[:64],
            status=str(row[5])[:16],
            objective=str(row[4])[:MAX_OBJECTIVE_CHARS],
        )
