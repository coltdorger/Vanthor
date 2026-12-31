"""The SQLite audit log and workspace policy store (ADR-0018).

One class implements both protocols, because one of their rules spans both:
a policy change and the audit record that explains it are written in one
transaction. The tables are in the same file as sessions and knowledge
(migration 4 in :mod:`vanthor.memory.sqlite`), and the connection rules are
that module's: one connection per operation, explicit transactions, bound
parameters only, the scope in every key and every statement.

What is specific to this store:

* **The chain is extended under the write lock.** ``BEGIN IMMEDIATE`` is
  taken before the last record is read, so two processes can never both
  decide that the next record is number 5 or that it follows the same hash.
* **Nothing here updates or deletes an audit record.** The table also has
  triggers that abort ``UPDATE`` and ``DELETE``, so a bug in a later version
  can't do it by accident either.
* **Rows are untrusted when read back.** The file may have been edited. A
  record that doesn't validate is a storage error, and :meth:`verify`
  recomputes every hash from the stored strings.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError

from vanthor.core.errors import PolicyConflict, StorageError
from vanthor.memory.audit import (
    AUDIT_EXPORTED,
    GENESIS_HASH,
    AuditEntry,
    AuditRecord,
    ChainStatus,
    canonical_json,
    record_hash,
    verify_chain,
)
from vanthor.memory.audit_export import Row, select
from vanthor.memory.members import ROLE_FIELD
from vanthor.memory.policies import MAX_POLICY_CHARS, StoredPolicy
from vanthor.memory.sqlite import DEFAULT_BUSY_TIMEOUT_SECONDS, Connection, SQLiteDatabase
from vanthor.memory.store import NO_REVISION, Scope

_SQL_TABLE_EXISTS = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?"
_SQL_GET_POLICY = (
    "SELECT document, revision, updated_at FROM workspace_policies "
    "WHERE user_id = ? AND workspace_id = ?"
)
_SQL_INSERT_POLICY = (
    "INSERT INTO workspace_policies (user_id, workspace_id, document, revision, updated_at) "
    "VALUES (?, ?, ?, ?, ?)"
)
_SQL_UPDATE_POLICY = (
    "UPDATE workspace_policies SET document = ?, revision = ?, updated_at = ? "
    "WHERE user_id = ? AND workspace_id = ?"
)
_SQL_AUDIT_COLUMNS = "sequence, created_at, type, actor, execution_id, data, previous_hash, hash"
_SQL_AUDIT_HEAD = (
    "SELECT sequence, hash FROM audit_log "
    "WHERE user_id = ? AND workspace_id = ? ORDER BY sequence DESC LIMIT 1"
)
_SQL_AUDIT_INSERT = (
    "INSERT INTO audit_log (user_id, workspace_id, sequence, created_at, type, actor, "
    "execution_id, data, previous_hash, hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_SQL_AUDIT_NEWEST = (
    f"SELECT {_SQL_AUDIT_COLUMNS} FROM audit_log "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND type LIKE ? ESCAPE '\\' "
    "ORDER BY sequence DESC LIMIT ?"
)
# The newest record whose data has a given top-level field. ``instr`` over the
# stored JSON text is a first filter only (the text could hold the field's
# name somewhere deeper): the caller parses the record and looks.
_SQL_AUDIT_NEWEST_MENTIONING = (
    f"SELECT {_SQL_AUDIT_COLUMNS} FROM audit_log "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND instr(data, ?) > 0 "
    "ORDER BY sequence DESC LIMIT ?"
)
_SQL_AUDIT_ALL = (
    f"SELECT {_SQL_AUDIT_COLUMNS} FROM audit_log "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? ORDER BY sequence"
)

MAX_LIST_LIMIT = 10_000
_MENTION_SCAN_LIMIT = 100


def _now() -> datetime:
    return datetime.now(UTC)


class SQLiteSecurityStore:
    """An :class:`~vanthor.memory.audit.AuditLog` and a
    :class:`~vanthor.memory.policies.PolicyStore` in one SQLite file.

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
            path, busy_timeout_seconds=busy_timeout_seconds, label="security database"
        )
        self._clock = clock
        self._database.prepare()

    @property
    def path(self) -> Path:
        return self._database.path

    # ================================================================ audit
    def append(self, scope: Scope, entry: AuditEntry) -> AuditRecord:
        with self._database.transaction(write=True) as connection:
            return self._append(connection, scope, entry)

    def _append(self, connection: Connection, scope: Scope, entry: AuditEntry) -> AuditRecord:
        return append_record(connection, scope, entry, self._clock())

    def list_records(
        self, scope: Scope, *, limit: int = 50, type_prefix: str | None = None
    ) -> tuple[AuditRecord, ...]:
        if not 1 <= limit <= MAX_LIST_LIMIT:
            raise ValueError(f"limit must be between 1 and {MAX_LIST_LIMIT}")
        # LIKE has two wildcards. Escaped, a prefix is only ever a prefix.
        prefix = (type_prefix or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        with self._database.transaction(write=False) as connection:
            rows = connection.execute(
                _SQL_AUDIT_NEWEST, (scope.user_id, scope.workspace_id, prefix + "%", limit)
            ).fetchall()
        return tuple(_audit_record(scope, row) for row in reversed(rows))

    def newest_with_field(self, scope: Scope, field: str) -> AuditRecord | None:
        """The scope's newest record whose data has the top-level key ``field``."""
        needle = json.dumps(field) + ":"
        with self._database.transaction(write=False) as connection:
            rows = connection.execute(
                _SQL_AUDIT_NEWEST_MENTIONING,
                (scope.user_id, scope.workspace_id, needle, _MENTION_SCAN_LIMIT),
            ).fetchall()
        for row in rows:
            record = _audit_record(scope, row)
            if field in record.data:
                return record
        return None

    def verify(self, scope: Scope) -> ChainStatus:
        with self._database.transaction(write=False) as connection:
            rows = _rows(connection.execute(_SQL_AUDIT_ALL, (scope.user_id, scope.workspace_id)))
        return verify_chain(scope, rows)

    def export_records(
        self,
        scope: Scope,
        *,
        since: datetime | None,
        until: datetime | None,
        actor: str,
        write: Callable[[tuple[Row, ...], int, str], str],
    ) -> tuple[tuple[Row, ...], AuditRecord]:
        """Hand a run of ``scope``'s records to ``write`` and record that it
        was exported, in one write (ADR-0024, section 9.3).

        The rows are read under the write lock, so the file holds the log as
        it was at one moment and the record that follows names exactly what
        is in it. ``write`` gets the chosen rows, the number of records the
        whole log has and its head hash, writes its file and returns the
        file's SHA-256. If it raises, nothing is recorded: there is no
        record of an export that wrote nothing. The record holds numbers and
        hashes, never the file's path.

        Raises :class:`StorageError` when no record is in the range.
        """
        with self._database.transaction(write=True) as connection:
            every = _rows(connection.execute(_SQL_AUDIT_ALL, (scope.user_id, scope.workspace_id)))
            chosen = select(every, since=since, until=until)
            if not chosen:
                raise StorageError(
                    f"no audit record of {scope} is in that range: nothing was exported"
                )
            sha256 = write(chosen, len(every), every[-1][7])
            record = self._append(
                connection,
                scope,
                AuditEntry(
                    type=AUDIT_EXPORTED,
                    actor=actor,
                    data={
                        "first": chosen[0][0],
                        "last": chosen[-1][0],
                        "records": len(chosen),
                        "head": chosen[-1][7],
                        "sha256": sha256,
                        "whole_log": len(chosen) == len(every),
                    },
                ),
            )
        return chosen, record

    # ================================================================ policy
    def get_policy(self, scope: Scope) -> StoredPolicy | None:
        with self._database.transaction(write=False) as connection:
            return _get_policy(connection, scope)

    def put_policy(
        self,
        scope: Scope,
        document: str,
        *,
        expected_revision: str = NO_REVISION,
        audit: AuditEntry,
    ) -> tuple[StoredPolicy, AuditRecord]:
        if not 2 <= len(document) <= MAX_POLICY_CHARS:
            raise StorageError(f"a policy document must be 2 to {MAX_POLICY_CHARS} characters")
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=True) as connection:
            existing = _get_policy(connection, scope)
            current = NO_REVISION if existing is None else existing.revision
            if current != expected_revision:
                raise PolicyConflict(
                    f"the policy for {scope} was changed by another command in the meantime: "
                    "nothing was written, run the command again"
                )
            revision, now = uuid.uuid4().hex, self._clock().isoformat()
            if existing is None:
                connection.execute(_SQL_INSERT_POLICY, (*key, document, revision, now))
            else:
                connection.execute(_SQL_UPDATE_POLICY, (document, revision, now, *key))
            record = self._append(connection, scope, audit)
            stored = _get_policy(connection, scope)
        if stored is None:  # pragma: no cover - it was written in this transaction
            raise StorageError(f"the policy for {scope} disappeared while it was being stored")
        return stored, record


# The role the person who typed this command acts in (ADR-0024, section 9.2,
# decision 111): who, in which workspace, and as what. None in a workspace
# with no members list, which is every workspace until a person makes one.
_ROLE_IN_FORCE: tuple[str, Scope, str] | None = None


def set_role_in_force(actor: str, scope: Scope, role: str) -> None:
    """Say in which role ``actor`` acts in ``scope`` for the rest of this
    command. Called by the role check of the command line and by nothing
    else. From then on every record that ``actor`` causes in ``scope``
    carries the role (:data:`~vanthor.memory.members.ROLE_FIELD`).

    This is process-wide state, which this package otherwise avoids. It is
    here because the alternative was a ``role`` argument on every method of
    every store that writes a record (more than forty), each of which could
    be forgotten: one command is one process, and the one function that
    appends a record is the one place that can't be passed by.
    """
    global _ROLE_IN_FORCE
    _ROLE_IN_FORCE = (actor, scope, role)


def clear_role_in_force() -> None:
    """Forget the role: before a command is checked, and after it ended."""
    global _ROLE_IN_FORCE
    _ROLE_IN_FORCE = None


def role_in_force() -> tuple[str, Scope, str] | None:
    return _ROLE_IN_FORCE


def _with_role(scope: Scope, entry: AuditEntry) -> AuditEntry:
    """``entry`` with the role its actor acts in, when one is in force for
    this actor in this scope. A record of the worker, of the runtime or of
    another workspace is left as it is: the role is a person's, in one
    workspace."""
    held = _ROLE_IN_FORCE
    if held is None or held[0] != entry.actor or held[1] != scope or ROLE_FIELD in entry.data:
        return entry
    try:
        return AuditEntry.model_validate(
            {**entry.model_dump(), "data": {**entry.data, ROLE_FIELD: held[2]}}
        )
    except ValidationError:
        # A record already at the size bound stays the record it was: losing
        # the role of one record is better than losing the record.
        return entry


def append_record(
    connection: Connection, scope: Scope, entry: AuditEntry, now: datetime
) -> AuditRecord:
    """Extend ``scope``'s chain by ``entry``, inside the caller's write transaction.

    The one place a record is added. The usage store calls it too, so that a
    budget change and its record are one write, like a policy change. And so
    the one place the role of the person at the command line is added to a
    record (:func:`set_role_in_force`).
    """
    entry = _with_role(scope, entry)
    key = (scope.user_id, scope.workspace_id)
    head = connection.execute(_SQL_AUDIT_HEAD, key).fetchone()
    sequence, previous = (1, GENESIS_HASH) if head is None else (int(head[0]) + 1, str(head[1]))
    timestamp = now.isoformat()
    data_json = canonical_json(entry.data)
    digest = record_hash(
        scope,
        sequence=sequence,
        timestamp=timestamp,
        type_=entry.type,
        actor=entry.actor,
        execution_id=entry.execution_id,
        data_json=data_json,
        previous_hash=previous,
    )
    row = (
        sequence,
        timestamp,
        entry.type,
        entry.actor,
        entry.execution_id,
        data_json,
        previous,
        digest,
    )
    connection.execute(_SQL_AUDIT_INSERT, (*key, *row))
    return _audit_record(scope, row)


def _rows(cursor: Iterable[tuple[object, ...]]) -> list[Row]:
    """Stored audit rows, each field as the text or number it is stored as."""
    return [
        (
            int(row[0]),  # type: ignore[call-overload]
            str(row[1]),
            str(row[2]),
            str(row[3]),
            str(row[4]),
            str(row[5]),
            str(row[6]),
            str(row[7]),
        )
        for row in cursor
    ]


def read_audit_rows(path: Path, scope: Scope) -> tuple[Row, ...]:
    """Every audit row of ``scope`` in the database at ``path``, in order,
    changing nothing: no file is created and no migration runs. For a
    command that only looks (``vanthor report``, the retention line of
    ``vanthor status``). A missing file, or a database from before the log
    existed, holds none."""
    if not path.is_file():
        return ()
    database = SQLiteDatabase(path, label="security database", read_only=True)
    with database.transaction(write=False) as connection:
        if connection.execute(_SQL_TABLE_EXISTS, ("audit_log",)).fetchone() is None:
            return ()
        return tuple(_rows(connection.execute(_SQL_AUDIT_ALL, (scope.user_id, scope.workspace_id))))


def read_stored_policy(path: Path, scope: Scope) -> StoredPolicy | None:
    """The scope's stored policy in the database at ``path``, changing nothing.

    Unlike creating a :class:`SQLiteSecurityStore`, this creates no file and
    runs no migration. It is how ``vanthor run`` finds out whether a workspace
    has a policy of its own before it touches a database that may not exist,
    or that may only ever have held sessions. A database from before policies
    existed has none.
    """
    if not path.is_file():
        return None
    database = SQLiteDatabase(path, label="security database")
    with database.transaction(write=False) as connection:
        if connection.execute(_SQL_TABLE_EXISTS, ("workspace_policies",)).fetchone() is None:
            return None
        return _get_policy(connection, scope)


def has_security_tables(path: Path) -> bool:
    """Whether the database at ``path`` exists and has the audit and policy
    tables. Changes nothing: a reader uses it to treat a missing or older
    database as empty instead of creating or migrating it."""
    if not path.is_file():
        return False
    database = SQLiteDatabase(path, label="security database")
    with database.transaction(write=False) as connection:
        return connection.execute(_SQL_TABLE_EXISTS, ("audit_log",)).fetchone() is not None


def _get_policy(connection: Connection, scope: Scope) -> StoredPolicy | None:
    row = connection.execute(_SQL_GET_POLICY, (scope.user_id, scope.workspace_id)).fetchone()
    if row is None:
        return None
    document, revision, updated_at = row
    try:
        return StoredPolicy(
            scope=scope,
            document=str(document),
            revision=str(revision),
            updated_at=datetime.fromisoformat(str(updated_at)),
        )
    except (ValidationError, ValueError) as exc:
        raise StorageError(f"the stored policy for {scope} is not valid") from exc


def _audit_record(scope: Scope, row: tuple[object, ...]) -> AuditRecord:
    sequence, timestamp, type_, actor, execution_id, data_json, previous_hash, digest = row
    where = f"audit record {sequence} for {scope}"
    try:
        data = json.loads(str(data_json))
        if not isinstance(data, dict):
            raise ValueError("not an object")
        return AuditRecord(
            scope=scope,
            sequence=sequence,  # type: ignore[arg-type]  # validated by the model
            timestamp=datetime.fromisoformat(str(timestamp)),
            type=str(type_),
            actor=str(actor),
            execution_id=str(execution_id),
            data=data,
            previous_hash=str(previous_hash),
            hash=str(digest),
        )
    except (ValidationError, ValueError) as exc:
        raise StorageError(f"{where} is not a valid stored record") from exc
