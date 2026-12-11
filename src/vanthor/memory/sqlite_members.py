"""The SQLite members list and workspace rules (ADR-0024, section 9).

Stored like a policy: per workspace, changed only by a person's command
(``cli/members.py`` and, for the retention statement, ``cli/audit.py``), and
every change with its audit record in one write. Nothing else writes these
two tables: no setting, no tool and no model, and no tool can read them.

* **Reading never creates anything.** :func:`read_membership` opens the file
  for reading only and migrates nothing. A missing file, or a database from
  before the tables existed, has no list and no rule, which is true of it.
* **A change is checked under the write lock.** The command line asks first
  whether the account may. The store asks again in the write, against the
  rows as they are then: who may change a list is decided by the list.
* **A list never loses its last owner while it has anyone else.** The first
  member is an owner, and an owner is removed or given another role only
  while another owner stays, or as the last member of all. An empty list
  is no list, and the four-eyes rule is cleared with it.
* **The four-eyes rule is read where it is enforced.** :func:`four_eyes` is
  called by the stores that approve, inside the write that approves.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError

from vanthor.core.errors import StorageError
from vanthor.memory import sqlite
from vanthor.memory.audit import (
    AUDIT_RETENTION,
    MEMBERS_ADDED,
    MEMBERS_CHANGED,
    MEMBERS_FOUR_EYES,
    MEMBERS_REMOVED,
    AuditEntry,
    AuditRecord,
)
from vanthor.memory.members import (
    MAX_KEEP_DAYS,
    MAX_MEMBERS,
    Member,
    Membership,
    MembersRefused,
    Role,
    Rules,
    account_key,
    why_not_account,
)
from vanthor.memory.sqlite import Connection, SQLiteDatabase, schema_version
from vanthor.memory.sqlite_security import append_record
from vanthor.memory.store import Scope

_TABLE_EXISTS = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?"
_SQL_MEMBERS = (
    "SELECT account, role, added_at, added_by FROM workspace_members "
    "WHERE user_id = ? AND workspace_id = ? ORDER BY account_key"
)
_SQL_PUT_MEMBER = (
    "INSERT INTO workspace_members "
    "(user_id, workspace_id, account_key, account, role, added_at, added_by) "
    "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (user_id, workspace_id, account_key) "
    "DO UPDATE SET role = excluded.role, added_at = excluded.added_at, "
    "added_by = excluded.added_by"
)
# The one statement that removes a member. It names no other table: nothing
# here can remove an audit record, a task or anything else.
_SQL_REMOVE_MEMBER = (
    "DELETE FROM workspace_members WHERE user_id = ? AND workspace_id = ? AND account_key = ?"
)
_SQL_RULES = (
    "SELECT four_eyes, audit_keep_days FROM workspace_rules WHERE user_id = ? AND workspace_id = ?"
)
_SQL_PUT_RULES = (
    "INSERT INTO workspace_rules "
    "(user_id, workspace_id, four_eyes, audit_keep_days, updated_at, updated_by) "
    "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (user_id, workspace_id) DO UPDATE SET "
    "four_eyes = excluded.four_eyes, audit_keep_days = excluded.audit_keep_days, "
    "updated_at = excluded.updated_at, updated_by = excluded.updated_by"
)


def _now() -> datetime:
    return datetime.now(UTC)


def _has(connection: Connection, table: str) -> bool:
    return connection.execute(_TABLE_EXISTS, (table,)).fetchone() is not None


def _members(connection: Connection, scope: Scope) -> tuple[Member, ...]:
    if not _has(connection, "workspace_members"):
        return ()
    rows = connection.execute(_SQL_MEMBERS, (scope.user_id, scope.workspace_id)).fetchall()
    found = []
    for account, role, added_at, added_by in rows:
        try:
            found.append(
                Member(
                    account=str(account),
                    role=role,
                    added_at=datetime.fromisoformat(str(added_at)),
                    added_by=str(added_by),
                )
            )
        except (ValidationError, ValueError) as exc:
            # A row that can't be read is never "nobody is on the list":
            # that would let every account do everything.
            raise StorageError(f"the stored members list of {scope} can't be read") from exc
    return tuple(found)


def _rules(connection: Connection, scope: Scope) -> Rules:
    if not _has(connection, "workspace_rules"):
        return Rules()
    row = connection.execute(_SQL_RULES, (scope.user_id, scope.workspace_id)).fetchone()
    if row is None:
        return Rules()
    try:
        return Rules(
            four_eyes=bool(row[0]), audit_keep_days=None if row[1] is None else int(row[1])
        )
    except (ValidationError, ValueError, TypeError) as exc:
        raise StorageError(f"the stored rules of {scope} can't be read") from exc


def membership(connection: Connection, scope: Scope) -> Membership:
    """The members and rules of ``scope``, inside the caller's transaction."""
    return Membership(members=_members(connection, scope), rules=_rules(connection, scope))


def four_eyes(connection: Connection, scope: Scope) -> bool:
    """Whether ``scope`` has the four-eyes rule on. For a store that
    approves, inside the write that approves."""
    return _rules(connection, scope).four_eyes


def read_membership(path: Path, scope: Scope) -> Membership:
    """The members and rules of ``scope`` in the database at ``path``,
    changing nothing. Raises :class:`StorageError` for a database that
    can't be read: never "no list"."""
    if not path.is_file():
        return Membership()
    database = SQLiteDatabase(path, label="workspace database", read_only=True)
    with database.transaction(write=False) as connection:
        version = schema_version(connection)
        if version > sqlite.LATEST_VERSION:
            # Written by a newer VANTHOR: its list may mean something this
            # code does not know, so it is not read as a list or as none
            # (decision 129). The sentence is the one a writing store says.
            raise StorageError(
                f"the workspace database at {path} has schema version {version}, and this "
                f"VANTHOR only knows versions up to {sqlite.LATEST_VERSION}: upgrade VANTHOR "
                "to use it"
            )
        return membership(connection, scope)


def _open(path: Path) -> SQLiteDatabase:
    database = SQLiteDatabase(path, label="workspace database")
    database.prepare()
    return database


def _may_change(found: Membership, actor: str, scope: Scope) -> None:
    """The check of the command line, again, under the write lock."""
    if found.listed and found.role_of(actor) != "owner":
        raise MembersRefused(
            f"only an owner changes the members list of {scope}, and {actor} is not one "
            "(any more): nothing was changed"
        )


def put_member(
    path: Path,
    scope: Scope,
    account: str,
    role: Role,
    *,
    actor: str,
    confirmation: str,
    clock: datetime | None = None,
) -> tuple[Membership, AuditRecord | None]:
    """Add ``account`` with ``role``, or give a listed account another role,
    with its audit record, in one write. Returns the list as it is then, and
    None for the record when nothing changed."""
    problem = why_not_account(account)
    if problem is not None:
        raise MembersRefused(f"an account name {problem}")
    key, now = account_key(account), clock or _now()
    database = _open(path)
    with database.transaction(write=True) as connection:
        found = membership(connection, scope)
        _may_change(found, actor, scope)
        existing = next((m for m in found.members if account_key(m.account) == key), None)
        if existing is not None and existing.role == role:
            return found, None
        if not found.listed and role != "owner":
            raise MembersRefused(
                f"the first member of {scope} must be an owner: a list with nobody who may "
                "change it could never be changed again. Nothing was stored"
            )
        if existing is not None and existing.role == "owner" and found.owners() == 1:
            raise MembersRefused(
                f"{existing.account} is the only owner of {scope}: add another owner first. "
                "Nothing was changed"
            )
        if existing is None and len(found.members) >= MAX_MEMBERS:
            raise MembersRefused(f"a members list holds at most {MAX_MEMBERS} accounts")
        # A listed account keeps the spelling it was added with.
        name = account if existing is None else existing.account
        connection.execute(
            _SQL_PUT_MEMBER,
            (scope.user_id, scope.workspace_id, key, name, role, now.isoformat(), actor),
        )
        data: dict[str, object] = {"account": name, "role": role, "confirmation": confirmation}
        if existing is not None:
            data["was"] = existing.role
        data["members"] = len(found.members) + (existing is None)
        record = append_record(
            connection,
            scope,
            AuditEntry(
                type=MEMBERS_ADDED if existing is None else MEMBERS_CHANGED,
                actor=actor,
                data=data,
            ),
            now,
        )
        return membership(connection, scope), record


def remove_member(
    path: Path,
    scope: Scope,
    account: str,
    *,
    actor: str,
    confirmation: str,
    clock: datetime | None = None,
) -> tuple[Membership, AuditRecord | None]:
    """Take ``account`` off the list, with its audit record, in one write.
    Removing the last member leaves no list: the workspace is then as it was
    before it had one, and the four-eyes rule is cleared in the same write."""
    key, now = account_key(account), clock or _now()
    database = _open(path)
    with database.transaction(write=True) as connection:
        found = membership(connection, scope)
        _may_change(found, actor, scope)
        existing = next((m for m in found.members if account_key(m.account) == key), None)
        if existing is None:
            return found, None
        last = len(found.members) == 1
        if existing.role == "owner" and found.owners() == 1 and not last:
            raise MembersRefused(
                f"{existing.account} is the only owner of {scope}, and other accounts are "
                "still on the list: add another owner first, or remove the others first. "
                "Nothing was changed"
            )
        connection.execute(_SQL_REMOVE_MEMBER, (scope.user_id, scope.workspace_id, key))
        data: dict[str, object] = {
            "account": existing.account,
            "was": existing.role,
            "confirmation": confirmation,
            "members": len(found.members) - 1,
        }
        if last and found.rules.four_eyes:
            _put_rules(
                connection, scope, found.rules.model_copy(update={"four_eyes": False}), actor, now
            )
            data["four_eyes"] = "cleared"
        record = append_record(
            connection, scope, AuditEntry(type=MEMBERS_REMOVED, actor=actor, data=data), now
        )
        return membership(connection, scope), record


def _put_rules(
    connection: Connection, scope: Scope, rules: Rules, actor: str, now: datetime
) -> None:
    connection.execute(
        _SQL_PUT_RULES,
        (
            scope.user_id,
            scope.workspace_id,
            int(rules.four_eyes),
            rules.audit_keep_days,
            now.isoformat(),
            actor,
        ),
    )


def set_four_eyes(
    path: Path,
    scope: Scope,
    on: bool,
    *,
    actor: str,
    confirmation: str,
    clock: datetime | None = None,
) -> AuditRecord | None:
    """Switch the four-eyes rule on or off, with its audit record, in one
    write. None when it was so already. It can be switched on only for a
    workspace with a members list: without one nobody is held to anything."""
    now = clock or _now()
    database = _open(path)
    with database.transaction(write=True) as connection:
        found = membership(connection, scope)
        _may_change(found, actor, scope)
        if found.rules.four_eyes == on:
            return None
        if on and not found.listed:
            raise MembersRefused(
                f"{scope} has no members list, so there is nobody the four-eyes rule could "
                "tell apart: add an owner first. Nothing was changed"
            )
        _put_rules(connection, scope, found.rules.model_copy(update={"four_eyes": on}), actor, now)
        return append_record(
            connection,
            scope,
            AuditEntry(
                type=MEMBERS_FOUR_EYES,
                actor=actor,
                data={"four_eyes": on, "confirmation": confirmation},
            ),
            now,
        )


def set_audit_keep_days(
    path: Path,
    scope: Scope,
    days: int | None,
    *,
    actor: str,
    confirmation: str,
    clock: datetime | None = None,
) -> AuditRecord | None:
    """State how long audit records are meant to be kept (None: withdraw the
    statement), with its audit record, in one write. None when it said so
    already. **A statement.** No code reads it to delete anything."""
    if days is not None and not 1 <= days <= MAX_KEEP_DAYS:
        raise MembersRefused(f"a number of days must be between 1 and {MAX_KEEP_DAYS}")
    now = clock or _now()
    database = _open(path)
    with database.transaction(write=True) as connection:
        found = membership(connection, scope)
        _may_change(found, actor, scope)
        if found.rules.audit_keep_days == days:
            return None
        _put_rules(
            connection, scope, found.rules.model_copy(update={"audit_keep_days": days}), actor, now
        )
        data: dict[str, object] = {
            "keep_days": days,
            "enforced": False,
            "confirmation": confirmation,
        }
        if found.rules.audit_keep_days is not None:
            data["was"] = found.rules.audit_keep_days
        return append_record(
            connection, scope, AuditEntry(type=AUDIT_RETENTION, actor=actor, data=data), now
        )
