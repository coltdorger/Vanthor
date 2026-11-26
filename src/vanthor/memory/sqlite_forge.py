"""The SQLite side of Forge (ADR-0022, slices 1 and 2): migrations 15 and
16 in :mod:`vanthor.memory.sqlite`, in the file the agents and the audit
log are in.

Everything here is reached through a person's command (``cli/forge.py``)
and by nothing else: it is the only module that opens this store. No tool
approves, cancels, creates or reads anything here. The one thing a tool is
ever handed is :class:`~vanthor.memory.forge.Changes`: a way to record one
write of one assignment (slice 2), which this store implements.

* **Every change is one write with its audit record.** A registration, a
  new assignment, an approval, a cancellation: the row and the record are
  one transaction.
* **Approving is checked under the write lock.** The assignment is read
  again, its text is compared with the hash it was stored under and with
  the hash the person was shown, the registration is compared with the
  revision the person was shown, the agents are looked up, and the checkout
  must be free. Any of these failing undoes what the step wrote and leaves
  a ``forge.refused`` record with the reason, so a refused approval is
  visible in the log and not only on a terminal that scrolled away.
* **A requirement is written once.** One ``INSERT`` names the column, and
  no ``UPDATE`` does.
* **Nothing is deleted.** A repository is marked removed and an assignment
  cancelled: the audit records and other rows name them.
* **One assignment per checkout.** Checked here with a readable refusal,
  and held by SQLite itself (a unique index over the rows that hold a
  checkout), across workspaces. A checkout inside another one is the same
  directory for this: it is refused when it is registered, and looked for
  again, among every assignment that holds a checkout, when one is
  approved.
* **An approval names the agents as they were shown.** Their revisions
  are compared under the write lock, like the registration's.
* **Reading is separate from changing.** ``read_only=True`` is the store of
  a command that only looks: it creates and migrates nothing, and a
  database from before migration 15 has no repository and no assignment.
* **The change set is written once per write.** A row of
  ``forge_changes``, its audit record and the file itself are one step:
  the store checks the write under its lock against the assignment as it
  is then (its state, its paths, its bounds, what the last row of the path
  left), inserts, and only then lets the file be written. A write that is
  refused, or a file that could not be written, undoes the step and leaves
  ``forge.refused``. No statement updates or deletes a row.
* **One bad row stops nothing.** A list names a row that can't be read as
  not valid and goes on, and ``remove`` and ``cancel`` work by the name
  alone. That includes a cell whose bytes are not text: every column of
  text is selected as its bytes (``CAST(... AS BLOB)``) and decoded here,
  row by row, because SQLite's driver would otherwise fail the whole
  statement on the first such cell.
"""

from __future__ import annotations

import re
import secrets
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path

from pydantic import ValidationError

from vanthor.core.errors import StorageError
from vanthor.memory.audit import (
    FORGE_ASSIGNMENT_APPROVED,
    FORGE_ASSIGNMENT_CANCELLED,
    FORGE_ASSIGNMENT_CREATED,
    FORGE_FILE_WRITTEN,
    FORGE_PATCH_EXPORTED,
    FORGE_REFUSED,
    FORGE_REPO_REGISTERED,
    FORGE_REPO_REMOVED,
    NO_EXECUTION,
    AuditEntry,
    arguments_digest,
    canonical_json,
)
from vanthor.memory.forge import (
    FILE_TOOLS,
    MAX_DRAFT_ASSIGNMENTS,
    MAX_FILE_BYTES,
    MAX_WRITES,
    TOOL_REFUSALS,
    WRITABLE_STATES,
    WRITE_TOOL,
    Approval,
    Assignment,
    AssignmentConfig,
    AssignmentStatus,
    Change,
    FileRefused,
    ForgeRepo,
    InvalidRow,
    PendingWrite,
    RefusalReason,
    RepoConfig,
    ToolRefusal,
    WriteAnswer,
    may_move,
    paths_overlap,
    requirement_hash,
    requirement_text,
    why_not_requirement,
    why_not_title,
    write_refusal,
)
from vanthor.memory.sqlite import DEFAULT_BUSY_TIMEOUT_SECONDS, Connection, SQLiteDatabase
from vanthor.memory.sqlite_agents import (
    CHANGES_VERSION,
    FORGE_VERSION,
    _get_agent,
    _moment,
    _now,
    _optional_moment,
    _stamp,
    readable_version,
)
from vanthor.memory.sqlite_security import append_record
from vanthor.memory.store import IDENTIFIER_PATTERN, Scope

MAX_LIST_LIMIT = 1000
_HASH = re.compile(r"[0-9a-f]{64}")
_NAME = re.compile(IDENTIFIER_PATTERN)
_ASSIGNMENT_ID = re.compile(r"fa_[0-9a-f]{12}")
# What a record names as a task: something with the shape of a name.
_TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_SQL_TABLE_EXISTS = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?"

# Text is selected as bytes and decoded by ``_cells``: see the module's
# last point.
_SQL_REPO_COLUMNS = (
    "CAST(name AS BLOB), CAST(status AS BLOB), CAST(path AS BLOB), CAST(config AS BLOB), "
    "CAST(revision AS BLOB), CAST(created_at AS BLOB), CAST(updated_at AS BLOB)"
)
_SQL_GET_REPO = (
    f"SELECT {_SQL_REPO_COLUMNS} FROM forge_repos "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND name = ?"
)
_SQL_LIST_REPOS = (
    f"SELECT {_SQL_REPO_COLUMNS} FROM forge_repos "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? ORDER BY name LIMIT ?"
)
# Whether a name is taken, and by what: nothing else of the row is read,
# so a row that can't be read can still be removed and registered again.
_SQL_REPO_STATUS = (
    "SELECT CAST(status AS BLOB) FROM forge_repos "
    "WHERE user_id = ? AND workspace_id = ? AND name = ?"
)
# Where the other registered repositories of the workspace are.
_SQL_REGISTERED_PATHS = (
    "SELECT CAST(path AS BLOB) FROM forge_repos "
    "WHERE user_id = ? AND workspace_id = ? AND status = 'registered' AND name != ?"
)
_SQL_INSERT_REPO = (
    "INSERT INTO forge_repos "
    "(user_id, workspace_id, name, status, path, config, revision, created_at, updated_at) "
    "VALUES (?, ?, ?, 'registered', ?, ?, ?, ?, ?)"
)
# Registering a name again. It names ``removed`` itself: a registered
# repository is never rewritten in place.
_SQL_REGISTER_AGAIN = (
    "UPDATE forge_repos SET status = 'registered', path = ?, config = ?, revision = ?, "
    "updated_at = ? "
    "WHERE user_id = ? AND workspace_id = ? AND name = ? AND status = 'removed'"
)
_SQL_REMOVE_REPO = (
    "UPDATE forge_repos SET status = 'removed', revision = ?, updated_at = ? "
    "WHERE user_id = ? AND workspace_id = ? AND name = ? AND status != 'removed'"
)

_SQL_ASSIGNMENT_COLUMNS = (
    "CAST(id AS BLOB), CAST(repo AS BLOB), CAST(title AS BLOB), CAST(requirement AS BLOB), "
    "CAST(requirement_sha256 AS BLOB), CAST(status AS BLOB), CAST(config AS BLOB), "
    "CAST(approval AS BLOB), CAST(created_at AS BLOB), CAST(created_by AS BLOB), "
    "CAST(approved_at AS BLOB), CAST(approved_by AS BLOB), CAST(cancelled_at AS BLOB), "
    "CAST(cancelled_by AS BLOB)"
)
_SQL_GET_ASSIGNMENT = (
    f"SELECT {_SQL_ASSIGNMENT_COLUMNS} FROM forge_assignments "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND id = ?"
)
# Newest first: what a person is working on is what they made last.
_SQL_LIST_ASSIGNMENTS = (
    f"SELECT {_SQL_ASSIGNMENT_COLUMNS} FROM forge_assignments "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? ORDER BY seq DESC LIMIT ?"
)
_SQL_LIST_ASSIGNMENTS_BY_STATUS = (
    f"SELECT {_SQL_ASSIGNMENT_COLUMNS} FROM forge_assignments "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND status = ? ORDER BY seq DESC LIMIT ?"
)
_SQL_COUNT_DRAFTS = (
    "SELECT COUNT(*) FROM forge_assignments "
    "WHERE user_id = ? AND workspace_id = ? AND status = 'draft'"
)
_SQL_NEXT_SEQ = (
    "SELECT COALESCE(MAX(seq), 0) + 1 FROM forge_assignments WHERE user_id = ? AND workspace_id = ?"
)
# The one statement that writes a requirement. It always writes a draft.
_SQL_INSERT_ASSIGNMENT = (
    "INSERT INTO forge_assignments "
    "(user_id, workspace_id, id, repo, title, requirement, requirement_sha256, status, config, "
    "created_at, created_by, seq) VALUES (?, ?, ?, ?, ?, ?, ?, 'draft', ?, ?, ?, ?)"
)
# Every assignment that holds a checkout, with where, and whether it is of
# the workspace that asks. **The one statement here that is not scoped**,
# and on purpose: a directory on this machine is one directory whichever
# workspace registered it, and two assignments in it, or in one inside the
# other, are two agents in one place. Nothing of another workspace's row is
# shown: its ID is used only when the third column says it is ours. The
# states are those of ``memory.forge.FREE_OF_CHECKOUT`` (a test holds the
# two equal), and of the unique index of migration 15.
_SQL_HOLDERS = (
    "SELECT CAST(id AS BLOB), CAST(checkout AS BLOB), (user_id = ? AND workspace_id = ?) "
    "FROM forge_assignments "
    "WHERE checkout != '' AND status NOT IN ('draft', 'cancelled')"
)
# The one statement that approves. It names ``draft`` itself: an assignment
# is approved once, whatever the code around this checked.
_SQL_APPROVE = (
    "UPDATE forge_assignments SET status = 'approved', approval = ?, checkout = ?, "
    "approved_at = ?, approved_by = ? "
    "WHERE user_id = ? AND workspace_id = ? AND id = ? AND status = 'draft'"
)
_SQL_ASSIGNMENT_STATE = (
    "SELECT CAST(status AS BLOB), CAST(repo AS BLOB) FROM forge_assignments "
    "WHERE user_id = ? AND workspace_id = ? AND id = ?"
)
# Any state but the last one: cancelling only takes away. By the ID alone,
# so that a row that can't be read can still be cancelled.
_SQL_CANCEL = (
    "UPDATE forge_assignments SET status = 'cancelled', cancelled_at = ?, cancelled_by = ? "
    "WHERE user_id = ? AND workspace_id = ? AND id = ? AND status != 'cancelled'"
)

# ---------------------------------------------------------------- the change set
_SQL_CHANGE_COLUMNS = (
    "CAST(seq AS BLOB), CAST(path AS BLOB), CAST(before_sha256 AS BLOB), "
    "CAST(after_sha256 AS BLOB), CAST(after_bytes AS BLOB), CAST(original AS BLOB), "
    "CAST(task_id AS BLOB), CAST(execution_id AS BLOB), CAST(created_at AS BLOB)"
)
# The rows of one assignment, in the order they were written.
_SQL_LIST_CHANGES = (
    f"SELECT {_SQL_CHANGE_COLUMNS} FROM forge_changes "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND assignment_id = ? ORDER BY seq LIMIT ?"
)
# What the bounds are worked out from, under the write lock: no file's text.
_SQL_CHANGE_SIZES = (
    "SELECT CAST(seq AS BLOB), CAST(path AS BLOB), CAST(after_sha256 AS BLOB), "
    "CAST(after_bytes AS BLOB) FROM forge_changes "
    "WHERE user_id = ? AND workspace_id = ? AND assignment_id = ? ORDER BY seq"
)
# The one statement that writes a row of the change set. No statement
# updates or deletes one.
_SQL_INSERT_CHANGE = (
    "INSERT INTO forge_changes "
    "(user_id, workspace_id, assignment_id, seq, path, before_sha256, after_sha256, "
    "after_bytes, original, task_id, execution_id, created_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
# Who the audit log names for what a file tool did or was refused. The run
# is in the record's execution.
FORGE_ACTOR = "forge"


class ForgeRefused(StorageError):
    """The store would not approve an assignment. Nothing of the approval
    was written, and a ``forge.refused`` record says why."""

    def __init__(self, reason: RefusalReason, message: str) -> None:
        super().__init__(message)
        self.reason: RefusalReason = reason


def requirement_hmac(key: bytes, text: str) -> str:
    """What an audit record holds of a requirement: an HMAC of the text
    under the audit key. A requirement is often a few sentences, and a plain
    hash of a few sentences can be guessed by hashing candidates (the
    reasoning of :func:`vanthor.memory.audit.arguments_digest`, which this
    is, with a name in front that keeps it apart from other digests)."""
    return arguments_digest(key, {"forge_requirement": text})


def path_hmac(key: bytes, path: str) -> str:
    """What an audit record holds of a path a model wrote: an HMAC under
    the audit key, with a name in front that keeps it apart from other
    digests. Whoever has the key can ask "was it this path?"."""
    return arguments_digest(key, {"forge_path": path})


def registration_hmac(key: bytes, path: str, config: RepoConfig) -> str:
    """What an audit record holds of a registration: an HMAC of where the
    checkout is and what may be done there. A path names a person's
    directories, so it is not in the log in the clear."""
    document = {"path": path, "config": config.model_dump(mode="json")}
    return arguments_digest(key, {"forge_registration": canonical_json(document)})


def new_assignment_id() -> str:
    """``fa_`` and twelve random hexadecimal characters. The harness makes
    it: it becomes part of a branch name later, and no person and no model
    chooses that."""
    return f"fa_{secrets.token_hex(6)}"


class SQLiteForgeStore:
    """Registered repositories and assignments, in the SQLite file the
    agents are in.

    ``read_only=True`` is the store of a command that only looks: it creates
    and migrates nothing, and every method that changes something raises.
    """

    def __init__(
        self,
        path: Path,
        *,
        busy_timeout_seconds: float = DEFAULT_BUSY_TIMEOUT_SECONDS,
        clock: Callable[[], datetime] = _now,
        id_factory: Callable[[], str] = new_assignment_id,
        read_only: bool = False,
        digest_key: bytes | None = None,
    ) -> None:
        self._database = SQLiteDatabase(
            path,
            busy_timeout_seconds=busy_timeout_seconds,
            label="forge database",
            read_only=read_only,
        )
        self._clock = clock
        self._new_id = id_factory
        # For the digest of a path in the record of a write: a tool that
        # is handed this store as its ``Changes`` hands over no key.
        self._digest_key = digest_key
        if not read_only:
            self._database.prepare()

    @property
    def path(self) -> Path:
        return self._database.path

    def _has_forge(self, connection: Connection) -> bool:
        return readable_version(self._database, connection) >= FORGE_VERSION

    # ================================================================ repositories
    def get_repo(self, scope: Scope, name: str) -> ForgeRepo | None:
        """One repository, registered or removed, or None. Raises
        :class:`StorageError` for a row that can't be read."""
        with self._database.transaction(write=False) as connection:
            if not self._has_forge(connection):
                return None
            return _get_repo(connection, scope, name)

    def list_repos(
        self, scope: Scope, *, limit: int = MAX_LIST_LIMIT
    ) -> tuple[ForgeRepo | InvalidRow, ...]:
        """Every stored repository of ``scope``, by name. A row that can't
        be read is listed as not valid: a row a person can't see is one
        they can't remove."""
        _check_limit(limit)
        with self._database.transaction(write=False) as connection:
            if not self._has_forge(connection):
                return ()
            rows = connection.execute(
                _SQL_LIST_REPOS, (scope.user_id, scope.workspace_id, limit)
            ).fetchall()
        return tuple(_stored_repo(scope, row) for row in rows)

    def register_repo(
        self,
        scope: Scope,
        name: str,
        *,
        path: str,
        config: RepoConfig,
        actor: str,
        confirmation: str,
        digest_key: bytes | None = None,
    ) -> ForgeRepo:
        """Store a registration, by a person's decision, with its record.

        A name that was removed can be registered again (the row is
        rewritten, with a new revision). A name that is registered is
        refused: ``remove`` first, so that changing where agents may write
        is two visible steps. Raises :class:`StorageError`.
        """
        if _NAME.fullmatch(name) is None:
            raise StorageError(
                "a repository's name must be 1 to 64 letters, digits, dots, dashes or "
                "underscores, and start with a letter or a digit"
            )
        key = (scope.user_id, scope.workspace_id)
        document = config.model_dump_json()
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            existing = connection.execute(_SQL_REPO_STATUS, (*key, name)).fetchone()
            if existing is not None and _shown(existing[0]) != "removed":
                raise StorageError(
                    f"there already is a repository {name} for {scope}: `vanthor forge repo "
                    f"remove {name}` takes it away, and then it can be registered again"
                )
            for (other,) in connection.execute(_SQL_REGISTERED_PATHS, (*key, name)).fetchall():
                # A path that is not text is one no assignment can be
                # approved on: it is compared as far as it can be read.
                if paths_overlap(path, _shown(other)):
                    raise StorageError(
                        "that checkout is, is inside, or holds a checkout that is already "
                        "registered in this workspace under another name: one directory is "
                        "one repository, and a checkout inside another is not one of its own"
                    )
            for _role, agent in config.roles.named():
                if agent and _get_agent(connection, scope, agent) is None:
                    raise StorageError(f"there is no agent {agent} for {scope}")
            revision = uuid.uuid4().hex
            stamp = _stamp(now)
            if existing is None:
                connection.execute(
                    _SQL_INSERT_REPO, (*key, name, path, document, revision, stamp, stamp)
                )
            else:
                connection.execute(
                    _SQL_REGISTER_AGAIN, (path, document, revision, stamp, *key, name)
                )
            stored = _get_repo(connection, scope, name)
            if stored is None or stored.status != "registered":  # pragma: no cover
                raise StorageError(f"repository {name} disappeared while it was registered")
            append_record(
                connection,
                scope,
                AuditEntry(
                    type=FORGE_REPO_REGISTERED,
                    actor=actor,
                    data={
                        "repo": name,
                        "again": existing is not None,
                        "writable": len(config.writable),
                        "protected_added": len(config.protected),
                        "unreadable": len(config.unreadable),
                        **_role_names(config.roles.named()),
                        "confirmation": confirmation,
                        **(
                            {}
                            if digest_key is None
                            else {
                                "registration_hmac_sha256": registration_hmac(
                                    digest_key, path, config
                                )
                            }
                        ),
                    },
                ),
                now,
            )
            return stored

    def remove_repo(self, scope: Scope, name: str, *, actor: str) -> bool:
        """Mark a repository as removed, by its name alone, with its record.
        False when there is nothing to change. The row stays: assignments
        and audit records name it. Raises :class:`StorageError` when there
        is no such repository.

        An assignment that was approved on it keeps what its approval
        copied. No draft of it can be approved until it is registered
        again.
        """
        key = (scope.user_id, scope.workspace_id, name)
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            if connection.execute(_SQL_REPO_STATUS, key).fetchone() is None:
                raise StorageError(f"there is no repository {name} for {scope}")
            changed = connection.execute(
                _SQL_REMOVE_REPO, (uuid.uuid4().hex, _stamp(now), *key)
            ).rowcount
            if changed != 1:
                return False
            append_record(
                connection,
                scope,
                AuditEntry(
                    type=FORGE_REPO_REMOVED,
                    actor=actor,
                    # The name was matched against a stored row, and may be
                    # one no command would have stored.
                    data={"repo": name if _NAME.fullmatch(name) else "(not a name)"},
                ),
                now,
            )
            return True

    # ================================================================ assignments
    def get_assignment(self, scope: Scope, assignment_id: str) -> Assignment | None:
        """One assignment, or None. Raises :class:`StorageError` for a row
        that can't be read: whoever asks is about to show or decide it."""
        with self._database.transaction(write=False) as connection:
            if not self._has_forge(connection):
                return None
            return _get_assignment(connection, scope, assignment_id)

    def list_assignments(
        self, scope: Scope, *, status: AssignmentStatus | None = None, limit: int = 100
    ) -> tuple[Assignment | InvalidRow, ...]:
        """The assignments of ``scope``, newest first. A row that can't be
        read is listed as not valid, and does not hide the others."""
        _check_limit(limit)
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=False) as connection:
            if not self._has_forge(connection):
                return ()
            rows = (
                connection.execute(_SQL_LIST_ASSIGNMENTS, (*key, limit)).fetchall()
                if status is None
                else connection.execute(
                    _SQL_LIST_ASSIGNMENTS_BY_STATUS, (*key, status, limit)
                ).fetchall()
            )
        return tuple(_stored_assignment(scope, row) for row in rows)

    def create_assignment(
        self,
        scope: Scope,
        *,
        repo: str,
        title: str,
        requirement: str,
        config: AssignmentConfig,
        actor: str,
        digest_key: bytes | None = None,
    ) -> Assignment:
        """Store a draft, with its record. A draft authorizes nothing.

        ``requirement`` must already be in the form it is stored in
        (:func:`~vanthor.memory.forge.requirement_text`): the store changes
        no character of it, so the hash of what a person later reads is
        the hash of what they wrote. Roles the assignment does not name are
        the repository's. Raises :class:`StorageError`.
        """
        problem = why_not_title(title)
        if problem is not None:
            raise StorageError(f"the title {problem}")
        problem = why_not_requirement(requirement)
        if problem is None and requirement_text(requirement) != requirement:
            problem = "is not in the form a requirement is stored in"
        if problem is not None:
            raise StorageError(f"the requirement {problem}")
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            registered = _get_repo(connection, scope, repo)
            if registered is None or registered.status != "registered":
                raise StorageError(f"there is no registered repository {repo} for {scope}")
            (drafts,) = connection.execute(_SQL_COUNT_DRAFTS, key).fetchone()
            if int(drafts) >= MAX_DRAFT_ASSIGNMENTS:
                raise StorageError(
                    f"{MAX_DRAFT_ASSIGNMENTS} assignments of {scope} are drafts already: "
                    "approve or cancel some first"
                )
            stored_config = AssignmentConfig(
                roles=config.roles.over(registered.config.roles), cost_limit=config.cost_limit
            )
            for _role, agent in stored_config.roles.named():
                if agent and _get_agent(connection, scope, agent) is None:
                    raise StorageError(f"there is no agent {agent} for {scope}")
            assignment_id = self._new_id()
            if _ASSIGNMENT_ID.fullmatch(assignment_id) is None:
                raise StorageError("an assignment's ID was not made in the form of one")
            (seq,) = connection.execute(_SQL_NEXT_SEQ, key).fetchone()
            connection.execute(
                _SQL_INSERT_ASSIGNMENT,
                (
                    *key,
                    assignment_id,
                    repo,
                    title,
                    requirement,
                    requirement_hash(requirement),
                    stored_config.model_dump_json(),
                    _stamp(now),
                    actor,
                    seq,
                ),
            )
            created = _existing(connection, scope, assignment_id)
            append_record(
                connection,
                scope,
                AuditEntry(
                    type=FORGE_ASSIGNMENT_CREATED,
                    actor=actor,
                    data={
                        **_provenance(created),
                        "chars": len(requirement),
                        **_requirement_digest(digest_key, requirement),
                    },
                ),
                now,
            )
            return created

    def approve(
        self,
        scope: Scope,
        assignment_id: str,
        *,
        expected_hash: str,
        expected_repo_revision: str,
        expected_agent_revisions: Mapping[str, str],
        base_commit: str,
        base_branch: str = "",
        actor: str,
        confirmation: str,
        digest_key: bytes | None = None,
    ) -> Assignment:
        """Approve a draft, by a person's decision.

        ``expected_hash`` is the SHA-256 the person was shown with the
        requirement, ``expected_repo_revision`` the revision of the
        registration they were shown, and ``expected_agent_revisions`` the
        revision of each agent they were shown, by its name. All are
        compared under the write lock with the rows as they are then, and
        the text with its own hash: a row changed since the person read
        it, in any of these, approves nothing. ``base_commit`` is what the
        command line read from the checkout and showed.

        The approval, what it copies from the registration and the audit
        record are one transaction. Raises :class:`ForgeRefused` when a
        check fails: what the step wrote is undone, and a ``forge.refused``
        record with the reason is written in its place. Raises
        :class:`StorageError` for an assignment that does not exist.

        Approving queues nothing (ADR-0022, decision 23).
        """
        refusal: ForgeRefused | None = None
        approved: Assignment | None = None
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            state = connection.execute(
                _SQL_ASSIGNMENT_STATE, (scope.user_id, scope.workspace_id, assignment_id)
            ).fetchone()
            if state is None or _ASSIGNMENT_ID.fullmatch(assignment_id) is None:
                # Nothing to name in a record: the ID is what somebody typed.
                raise StorageError(f"there is no assignment {assignment_id} for {scope}")
            try:
                with self._database.step(connection):
                    approved = self._approve(
                        connection,
                        scope,
                        assignment_id,
                        expected_hash=expected_hash,
                        expected_repo_revision=expected_repo_revision,
                        expected_agent_revisions=expected_agent_revisions,
                        base_commit=base_commit,
                        base_branch=base_branch,
                        actor=actor,
                        confirmation=confirmation,
                        digest_key=digest_key,
                        now=now,
                    )
            except ForgeRefused as exc:
                refusal = exc
            except StorageError as exc:
                refusal = ForgeRefused("failed", exc.message)
            if refusal is not None:
                # The step is undone. The refusal is recorded in a step of
                # its own, and this transaction commits with only that.
                _record_refusal(
                    self._database, connection, scope, assignment_id, refusal.reason, actor, now
                )
        if refusal is not None or approved is None:
            raise refusal or StorageError(f"assignment {assignment_id} was not approved")
        return approved

    def _approve(
        self,
        connection: Connection,
        scope: Scope,
        assignment_id: str,
        *,
        expected_hash: str,
        expected_repo_revision: str,
        expected_agent_revisions: Mapping[str, str],
        base_commit: str,
        base_branch: str,
        actor: str,
        confirmation: str,
        digest_key: bytes | None,
        now: datetime,
    ) -> Assignment:
        what = f"assignment {assignment_id}"
        try:
            assignment = _existing(connection, scope, assignment_id)
        except StorageError as exc:
            raise ForgeRefused("invalid", exc.message) from exc
        if assignment.status != "draft" or not may_move(assignment.status, "approved"):
            raise ForgeRefused(
                "not_draft",
                f"{what} is {assignment.status}, not a draft: an assignment is approved once",
            )
        text = assignment.requirement
        actual = requirement_hash(text)
        if actual != assignment.requirement_sha256:
            raise ForgeRefused(
                "requirement_changed",
                f"the stored requirement of {what} is not the text that was stored (its hash "
                "does not match): nothing was approved. Cancel it and create it again",
            )
        if why_not_requirement(text) is not None or requirement_text(text) != text:
            # What `create` refuses is refused here again: a row somebody
            # wrote by hand may hold characters no terminal drew.
            raise ForgeRefused(
                "requirement_invalid",
                f"the stored requirement of {what} is not one that may be approved (it holds "
                "characters a terminal does not draw, or is too long): nothing was approved",
            )
        if _HASH.fullmatch(expected_hash) is None or expected_hash != actual:
            raise ForgeRefused(
                "requirement_changed",
                f"{what} is not the requirement that was shown (another sha256): nothing was "
                "approved. Look at it again",
            )
        try:
            repo = _get_repo(connection, scope, assignment.repo)
        except StorageError as exc:
            raise ForgeRefused("invalid", exc.message) from exc
        if repo is None or repo.status != "registered":
            raise ForgeRefused(
                "repo_removed",
                f"repository {assignment.repo} is not registered (any more): nothing was approved",
            )
        if repo.revision != expected_repo_revision:
            raise ForgeRefused(
                "registration_changed",
                f"the registration of repository {repo.name} is not the one that was shown: "
                "nothing was approved. Look at it again",
            )
        roles = assignment.config.roles
        problem = roles.problem()
        if problem is not None:
            raise ForgeRefused("roles_incomplete", f"{what}: {problem}. Nothing was approved")
        for role, agent in roles.named():
            try:
                found = _get_agent(connection, scope, agent)
            except StorageError as exc:
                raise ForgeRefused("invalid", exc.message) from exc
            if found is None or found.status != "enabled":
                raise ForgeRefused(
                    "agent_unavailable",
                    f"agent {agent} (the {role} of {what}) "
                    + ("does not exist" if found is None else "is disabled")
                    + ": nothing was approved",
                )
            if found.revision != expected_agent_revisions.get(agent):
                # Its tools, its model or its limits were changed after
                # the person read them (or it was never shown at all).
                raise ForgeRefused(
                    "agents_changed",
                    f"agent {agent} (the {role} of {what}) is not as it was shown: nothing "
                    "was approved. Look at it again",
                )
        try:
            approval = Approval(
                base_commit=base_commit,
                base_branch=base_branch,
                checkout=repo.path,
                repo_revision=repo.revision,
                writable=repo.config.writable,
                protected=repo.config.all_protected(),
                unreadable=repo.config.unreadable,
            )
        except ValidationError as exc:
            raise ForgeRefused(
                "invalid", f"what was read from the checkout of {what} is not a commit"
            ) from exc
        key = (scope.user_id, scope.workspace_id)
        busy = f"another assignment holds the checkout of repository {repo.name}"
        for holder, held, ours in connection.execute(_SQL_HOLDERS, key).fetchall():
            # The same directory, or one inside the other: registrations
            # are kept apart within a workspace, and this looks again,
            # across all of them.
            if not paths_overlap(repo.path, _shown(held)):
                continue
            where = f" ({_shown(holder)})" if ours else ", in another workspace"
            raise ForgeRefused(
                "checkout_busy",
                f"{busy}, or of one inside or around it{where}: one assignment per checkout. "
                "Nothing was approved",
            )
        try:
            with self._database.step(connection):
                changed = connection.execute(
                    _SQL_APPROVE,
                    (
                        approval.model_dump_json(),
                        repo.path,
                        _stamp(now),
                        actor,
                        *key,
                        assignment_id,
                    ),
                ).rowcount
        except StorageError as exc:
            if "UNIQUE" not in exc.message:
                raise
            # SQLite's own refusal: an assignment of another workspace
            # holds this directory.
            raise ForgeRefused(
                "checkout_busy", f"{busy}, in another workspace. Nothing was approved"
            ) from exc
        if changed != 1:  # pragma: no cover - it was a draft under this write lock
            raise ForgeRefused("not_draft", f"{what} is not a draft")
        approved = _existing(connection, scope, assignment_id)
        append_record(
            connection,
            scope,
            AuditEntry(
                type=FORGE_ASSIGNMENT_APPROVED,
                actor=actor,
                data={
                    **_provenance(approved),
                    "base_commit": approval.base_commit,
                    "writable": len(approval.writable),
                    "protected": len(approval.protected),
                    "unreadable": len(approval.unreadable),
                    "chars": len(text),
                    "confirmation": confirmation,
                    **_requirement_digest(digest_key, text),
                },
            ),
            now,
        )
        return approved

    def record_refusal(
        self, scope: Scope, assignment_id: str, reason: RefusalReason, *, actor: str
    ) -> None:
        """Record that an approval was refused before it reached
        :meth:`approve`, for a reason only the command line can see (the
        checkout moved between the question and the answer). Changes no
        assignment."""
        if _ASSIGNMENT_ID.fullmatch(assignment_id) is None:
            return
        with self._database.transaction(write=True) as connection:
            _record_refusal(
                self._database, connection, scope, assignment_id, reason, actor, self._clock()
            )

    def cancel(self, scope: Scope, assignment_id: str, *, actor: str) -> bool:
        """Cancel an assignment in any state but cancelled, by its ID alone,
        with its record. False when it already was. Final: a cancelled
        assignment is not approved, and it gives its checkout back. Raises
        :class:`StorageError` when there is no such assignment."""
        key = (scope.user_id, scope.workspace_id, assignment_id)
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            state = connection.execute(_SQL_ASSIGNMENT_STATE, key).fetchone()
            if state is None:
                raise StorageError(f"there is no assignment {assignment_id} for {scope}")
            changed = connection.execute(_SQL_CANCEL, (_stamp(now), actor, *key)).rowcount
            if changed != 1:
                return False
            before, repo = _shown(state[0]), _shown(state[1])
            append_record(
                connection,
                scope,
                AuditEntry(
                    type=FORGE_ASSIGNMENT_CANCELLED,
                    actor=actor,
                    # Read from a row that may not be valid: only what has
                    # the shape of a name goes into the record.
                    data={
                        "assignment": (
                            assignment_id
                            if _ASSIGNMENT_ID.fullmatch(assignment_id)
                            else "(not an id)"
                        ),
                        "repo": repo if _NAME.fullmatch(repo) else "(not a name)",
                        "was": before if before in {"draft", "approved"} else "(not a status)",
                    },
                ),
                now,
            )
            return True

    # ================================================================ the change set
    def list_changes(self, scope: Scope, assignment_id: str) -> tuple[Change | InvalidRow, ...]:
        """The rows of one assignment's change set, in the order they were
        written. A row that can't be read is listed as not valid, and does
        not hide the others. A database from before migration 16 has none."""
        key = (scope.user_id, scope.workspace_id, assignment_id)
        with self._database.transaction(write=False) as connection:
            if readable_version(self._database, connection) < CHANGES_VERSION:
                return ()
            rows = connection.execute(_SQL_LIST_CHANGES, (*key, MAX_LIST_LIMIT)).fetchall()
        return tuple(_stored_change(assignment_id, row) for row in rows)

    def record_write(
        self,
        scope: Scope,
        assignment_id: str,
        write: PendingWrite,
        *,
        apply: Callable[[], None],
    ) -> WriteAnswer:
        """Record one write of one file, and let it happen
        (:class:`~vanthor.memory.forge.Changes`).

        Under the write lock: the assignment is read again and must be in a
        state that writes, the path is asked against the approval as it is
        stored (``.git``, the lists that take away, then the writable
        patterns), the bounds are worked out from the rows, and the file
        must be what the path's last row left. Then the row and its audit
        record are inserted and ``apply`` writes the file, all in one step.
        If any of it fails the step is undone and a ``forge.refused``
        record is written in its place: no row without its file's write
        having been tried, and no row for a write that did not happen.

        Raises :class:`StorageError` only for an assignment that does not
        exist. Every refusal is an answer.
        """
        answer: WriteAnswer | None = None
        refusal: FileRefused | None = None
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            state = connection.execute(
                _SQL_ASSIGNMENT_STATE, (scope.user_id, scope.workspace_id, assignment_id)
            ).fetchone()
            if state is None or _ASSIGNMENT_ID.fullmatch(assignment_id) is None:
                raise StorageError(f"there is no assignment {assignment_id} for {scope}")
            try:
                with self._database.step(connection):
                    answer = self._write(connection, scope, assignment_id, write, apply, now)
            except FileRefused as exc:
                refusal = exc
            except OSError:
                refusal = FileRefused("write_failed", "the file could not be written")
            except StorageError:
                refusal = FileRefused("failed", "the write could not be recorded")
            if refusal is not None:
                _record_refusal(
                    self._database,
                    connection,
                    scope,
                    assignment_id,
                    refusal.reason or "write_failed",
                    FORGE_ACTOR,
                    now,
                    what=WRITE_TOOL,
                    task_id=write.task_id,
                    execution_id=write.execution_id,
                )
        if refusal is not None or answer is None:
            failed = refusal or FileRefused("failed", "the write could not be recorded")
            return WriteAnswer(
                accepted=False, reason=failed.reason or "write_failed", message=failed.message
            )
        return answer

    def _write(
        self,
        connection: Connection,
        scope: Scope,
        assignment_id: str,
        write: PendingWrite,
        apply: Callable[[], None],
        now: datetime,
    ) -> WriteAnswer:
        what = f"assignment {assignment_id}"
        try:
            assignment = _existing(connection, scope, assignment_id)
        except StorageError as exc:
            raise FileRefused("invalid", f"the stored {what} can't be read") from exc
        approval = assignment.approval
        if assignment.status not in WRITABLE_STATES or approval is None:
            raise FileRefused(
                "state", f"{what} is {assignment.status}: nothing is written for it (any more)"
            )
        if write.checkout != approval.checkout:
            raise FileRefused("state", f"{what} was approved for another checkout")
        # Asked again here, from the stored approval and today's built-in
        # lists: whatever the tool checked, no row names a path that is
        # not writable.
        refused = write_refusal(approval, write.path)
        if refused is not None:
            raise FileRefused(*refused)
        bounds = approval.narrowed()
        if write.after_bytes > bounds.max_file_bytes:
            raise FileRefused(
                "bound", f"a file is at most {bounds.max_file_bytes} bytes ({write.after_bytes})"
            )
        if (
            write.before_text is not None
            and len(write.before_text.encode("utf-8")) > MAX_FILE_BYTES
        ):
            raise FileRefused("bound", f"a file of more than {MAX_FILE_BYTES} bytes is not changed")
        key = (scope.user_id, scope.workspace_id, assignment_id)
        rows = connection.execute(_SQL_CHANGE_SIZES, key).fetchall()
        # Each path's last row: the hash it left, and its size.
        latest: dict[str, tuple[str, int]] = {}
        highest = 0
        try:
            for row in rows:
                number, path, after, size = _cells(row)
                highest = max(highest, int(number or ""))
                latest[path or ""] = (after or "", int(size or ""))
        except ValueError as exc:
            # The bounds can't be worked out from rows that can't be read.
            # This stops this assignment's writes and nothing else.
            raise FileRefused(
                "invalid",
                f"the change set of {what} has a row that can't be read: nothing more is "
                "written for it",
            ) from exc
        if len(rows) >= MAX_WRITES or highest >= MAX_WRITES:
            raise FileRefused("bound", f"{what} has made its {MAX_WRITES} writes")
        last = latest.get(write.path)
        if last is None and len(latest) >= bounds.max_files:
            raise FileRefused(
                "bound", f"{what} already changes {bounds.max_files} files: that is the most"
            )
        if last is not None and last[0] != write.before_sha256:
            raise FileRefused(
                "hash_mismatch",
                "the file is not as this assignment's last write left it: it was changed "
                "outside the change set. Nothing was written",
            )
        latest[write.path] = (write.after_sha256, write.after_bytes)
        total = sum(size for _hash, size in latest.values())
        if total > bounds.max_total_bytes:
            raise FileRefused(
                "bound",
                f"the files {what} changes would be {total} bytes together: the most is "
                f"{bounds.max_total_bytes}",
            )
        seq = highest + 1
        connection.execute(
            _SQL_INSERT_CHANGE,
            (
                *key,
                seq,
                write.path,
                write.before_sha256,
                write.after_sha256,
                write.after_bytes,
                # What the diff starts from: kept with the path's first row.
                write.before_text if last is None else None,
                write.task_id,
                write.execution_id,
                _stamp(now),
            ),
        )
        append_record(
            connection,
            scope,
            AuditEntry(
                type=FORGE_FILE_WRITTEN,
                actor=FORGE_ACTOR,
                execution_id=write.execution_id or NO_EXECUTION,
                data={
                    "assignment": assignment_id,
                    "repo": assignment.repo,
                    "seq": seq,
                    "created": write.before_text is None,
                    "bytes": write.after_bytes,
                    "files": len(latest),
                    "total_bytes": total,
                    "before_sha256": write.before_sha256,
                    "after_sha256": write.after_sha256,
                    **({"task": write.task_id} if write.task_id else {}),
                    **(
                        {}
                        if self._digest_key is None
                        else {"path_hmac_sha256": path_hmac(self._digest_key, write.path)}
                    ),
                },
            ),
            now,
        )
        # Last, inside the step: a file that can't be written undoes the
        # row and the record above.
        apply()
        return WriteAnswer(accepted=True, seq=seq, files=len(latest), total_bytes=total)

    def record_tool_refusal(
        self,
        scope: Scope,
        assignment_id: str,
        *,
        tool: str,
        reason: ToolRefusal,
        task_id: str = "",
        execution_id: str = "",
    ) -> None:
        """Leave ``forge.refused`` for a call a file tool refused before it
        reached :meth:`record_write` (:class:`~vanthor.memory.forge.Changes`).
        Only a tool's name and a reason from the fixed sets go in, and only
        for an assignment that exists. Changes no row."""
        if (
            tool not in FILE_TOOLS
            or reason not in TOOL_REFUSALS
            or _ASSIGNMENT_ID.fullmatch(assignment_id) is None
        ):
            return
        with self._database.transaction(write=True) as connection:
            state = connection.execute(
                _SQL_ASSIGNMENT_STATE, (scope.user_id, scope.workspace_id, assignment_id)
            ).fetchone()
            if state is None:
                return
            _record_refusal(
                self._database,
                connection,
                scope,
                assignment_id,
                reason,
                FORGE_ACTOR,
                self._clock(),
                what=tool,
                task_id=task_id,
                execution_id=execution_id,
            )

    def record_export(
        self,
        scope: Scope,
        assignment_id: str,
        *,
        patch_sha256: str,
        files: int,
        patch_bytes: int,
        actor: str,
        apply: Callable[[], None],
    ) -> None:
        """Record that a person exported the change set as a patch file,
        and let ``apply`` write that file, in one step: no record of an
        export that wrote nothing. The record holds the SHA-256 of the
        patch and counts, never where the file is. Raises
        :class:`StorageError` when the file could not be written (a
        ``forge.refused`` record says so) or there is no such assignment."""
        if _HASH.fullmatch(patch_sha256) is None:
            raise StorageError("a patch is named by the 64 characters of its sha256")
        failure: FileRefused | None = None
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            state = connection.execute(
                _SQL_ASSIGNMENT_STATE, (scope.user_id, scope.workspace_id, assignment_id)
            ).fetchone()
            if state is None or _ASSIGNMENT_ID.fullmatch(assignment_id) is None:
                raise StorageError(f"there is no assignment {assignment_id} for {scope}")
            try:
                with self._database.step(connection):
                    append_record(
                        connection,
                        scope,
                        AuditEntry(
                            type=FORGE_PATCH_EXPORTED,
                            actor=actor,
                            data={
                                "assignment": assignment_id,
                                "files": files,
                                "bytes": patch_bytes,
                                "patch_sha256": patch_sha256,
                            },
                        ),
                        now,
                    )
                    apply()
            except FileRefused as exc:
                failure = exc
            except OSError:
                failure = FileRefused("write_failed", "the patch file could not be written")
            if failure is not None:
                _record_refusal(
                    self._database,
                    connection,
                    scope,
                    assignment_id,
                    "write_failed",
                    actor,
                    now,
                    what="export",
                )
        if failure is not None:
            raise StorageError(failure.message)


def has_forge_tables(path: Path) -> bool:
    """Whether the database at ``path`` exists and has the forge tables.
    Changes nothing: a reader treats a missing or older database as empty."""
    if not path.is_file():
        return False
    database = SQLiteDatabase(path, label="forge database")
    with database.transaction(write=False) as connection:
        return connection.execute(_SQL_TABLE_EXISTS, ("forge_assignments",)).fetchone() is not None


def _check_limit(limit: int) -> None:
    if not 1 <= limit <= MAX_LIST_LIMIT:
        raise ValueError(f"limit must be 1 to {MAX_LIST_LIMIT}")


def _role_names(named: tuple[tuple[str, str], ...]) -> dict[str, object]:
    return {role: agent for role, agent in named if agent}


def _provenance(assignment: Assignment) -> dict[str, object]:
    """What an audit record names of an assignment: IDs and agents' names."""
    return {
        "assignment": assignment.id,
        "repo": assignment.repo,
        **_role_names(assignment.config.roles.named()),
        **(
            {}
            if assignment.config.cost_limit is None
            else {"cost_limit": str(assignment.config.cost_limit)}
        ),
    }


def _requirement_digest(digest_key: bytes | None, text: str) -> dict[str, object]:
    if digest_key is None:
        return {}
    return {"requirement_hmac_sha256": requirement_hmac(digest_key, text)}


def _record_refusal(
    database: SQLiteDatabase,
    connection: Connection,
    scope: Scope,
    assignment_id: str,
    reason: RefusalReason | ToolRefusal,
    actor: str,
    now: datetime,
    *,
    what: str = "approve",
    task_id: str = "",
    execution_id: str = "",
) -> None:
    """Append ``forge.refused`` in a step of its own, after the step it is
    about was undone. If even that can't be written, the refusal still
    reaches whoever asked: the caller raises or answers it. ``what`` is
    ``approve``, ``export`` or a file tool's name."""
    try:
        with database.step(connection):
            append_record(
                connection,
                scope,
                AuditEntry(
                    type=FORGE_REFUSED,
                    actor=actor,
                    execution_id=execution_id or NO_EXECUTION,
                    data={
                        "assignment": assignment_id,
                        "what": what,
                        "reason": reason,
                        **({"task": task_id} if _TASK_ID.fullmatch(task_id) else {}),
                    },
                ),
                now,
            )
    except StorageError:
        pass


def _get_repo(connection: Connection, scope: Scope, name: str) -> ForgeRepo | None:
    row = connection.execute(_SQL_GET_REPO, (scope.user_id, scope.workspace_id, name)).fetchone()
    return None if row is None else _repo(scope, row)


def _shown(cell: object) -> str:
    """One cell as text for a comparison or a name in a message, whatever
    it holds: bytes that are not UTF-8 become the replacement character.
    Never what a row is built from."""
    if isinstance(cell, bytes):
        return cell.decode("utf-8", errors="replace")
    return "" if cell is None else str(cell)


def _cells(row: tuple[object, ...]) -> tuple[str | None, ...]:
    """A row that was selected as bytes, as text. Raises
    :class:`ValueError` for a cell that is not UTF-8."""
    return tuple(
        cell.decode("utf-8") if isinstance(cell, bytes) else None if cell is None else str(cell)
        for cell in row
    )


def _repo(scope: Scope, row: tuple[object, ...]) -> ForgeRepo:
    what = f"the stored repository {_shown(row[0])}"
    try:
        cells = _cells(row)
        return ForgeRepo(
            name=cells[0],  # type: ignore[arg-type]  # validated by the model
            scope=scope,
            status=cells[1],  # type: ignore[arg-type]
            path=cells[2],  # type: ignore[arg-type]
            config=RepoConfig.model_validate_json(cells[3] or ""),
            revision=cells[4],  # type: ignore[arg-type]
            created_at=_moment(cells[5], what),
            updated_at=_moment(cells[6], what),
        )
    except ValueError as exc:
        # A ValidationError and a UnicodeDecodeError are both one.
        raise StorageError(f"{what} is not valid and can't be used") from exc


def _stored_repo(scope: Scope, row: tuple[object, ...]) -> ForgeRepo | InvalidRow:
    try:
        return _repo(scope, row)
    except StorageError:
        return InvalidRow(id=_shown(row[0]), status=_shown(row[1]))


def _get_assignment(connection: Connection, scope: Scope, assignment_id: str) -> Assignment | None:
    row = connection.execute(
        _SQL_GET_ASSIGNMENT, (scope.user_id, scope.workspace_id, assignment_id)
    ).fetchone()
    return None if row is None else _assignment(scope, row)


def _existing(connection: Connection, scope: Scope, assignment_id: str) -> Assignment:
    assignment = _get_assignment(connection, scope, assignment_id)
    if assignment is None:
        raise StorageError(f"there is no assignment {assignment_id} for {scope}")
    return assignment


def _assignment(scope: Scope, row: tuple[object, ...]) -> Assignment:
    what = f"the stored assignment {_shown(row[0])}"
    try:
        cells = _cells(row)
        return Assignment(
            id=cells[0],  # type: ignore[arg-type]  # validated by the model
            scope=scope,
            repo=cells[1],  # type: ignore[arg-type]
            title=cells[2],  # type: ignore[arg-type]
            requirement=cells[3],  # type: ignore[arg-type]
            requirement_sha256=cells[4],  # type: ignore[arg-type]
            status=cells[5],  # type: ignore[arg-type]
            config=AssignmentConfig.model_validate_json(cells[6] or ""),
            approval=None if not cells[7] else Approval.model_validate_json(cells[7]),
            created_at=_moment(cells[8], what),
            created_by=cells[9] or "",
            approved_at=_optional_moment(cells[10], what),
            approved_by=cells[11] or "",
            cancelled_at=_optional_moment(cells[12], what),
            cancelled_by=cells[13] or "",
        )
    except ValueError as exc:
        raise StorageError(f"{what} is not valid and can't be used") from exc


def _stored_assignment(scope: Scope, row: tuple[object, ...]) -> Assignment | InvalidRow:
    try:
        return _assignment(scope, row)
    except StorageError:
        return InvalidRow(id=_shown(row[0]), status=_shown(row[5]))


def _change(assignment_id: str, row: Sequence[object]) -> Change:
    what = f"row {_shown(row[0])} of the change set of {assignment_id}"
    try:
        cells = _cells(tuple(row))
        return Change(
            assignment_id=assignment_id,
            seq=int(cells[0] or ""),
            path=cells[1],  # type: ignore[arg-type]  # validated by the model
            before_sha256=cells[2],  # type: ignore[arg-type]
            after_sha256=cells[3],  # type: ignore[arg-type]
            after_bytes=int(cells[4] or ""),
            original=cells[5],
            task_id=cells[6] or "",
            execution_id=cells[7] or "",
            created_at=_moment(cells[8], what),
        )
    except ValueError as exc:
        raise StorageError(f"{what} is not valid and can't be used") from exc


def _stored_change(assignment_id: str, row: Sequence[object]) -> Change | InvalidRow:
    try:
        return _change(assignment_id, row)
    except StorageError:
        return InvalidRow(id=_shown(row[0]), status="change")
