"""The SQLite side of Forge (ADR-0022, slice 1): migration 15 in
:mod:`vanthor.memory.sqlite`, in the file the agents and the audit log are
in.

Everything here is called by a person's command (``cli/forge.py``) and by
nothing else. There is no tool for any of it, and no run reads these rows.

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
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path

from pydantic import ValidationError

from vanthor.core.errors import StorageError
from vanthor.memory.audit import (
    FORGE_ASSIGNMENT_APPROVED,
    FORGE_ASSIGNMENT_CANCELLED,
    FORGE_ASSIGNMENT_CREATED,
    FORGE_REFUSED,
    FORGE_REPO_REGISTERED,
    FORGE_REPO_REMOVED,
    AuditEntry,
    arguments_digest,
    canonical_json,
)
from vanthor.memory.forge import (
    MAX_DRAFT_ASSIGNMENTS,
    Approval,
    Assignment,
    AssignmentConfig,
    AssignmentStatus,
    ForgeRepo,
    InvalidRow,
    RefusalReason,
    RepoConfig,
    may_move,
    paths_overlap,
    requirement_hash,
    requirement_text,
    why_not_requirement,
    why_not_title,
)
from vanthor.memory.sqlite import DEFAULT_BUSY_TIMEOUT_SECONDS, Connection, SQLiteDatabase
from vanthor.memory.sqlite_agents import (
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
    ) -> None:
        self._database = SQLiteDatabase(
            path,
            busy_timeout_seconds=busy_timeout_seconds,
            label="forge database",
            read_only=read_only,
        )
        self._clock = clock
        self._new_id = id_factory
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
    reason: RefusalReason,
    actor: str,
    now: datetime,
) -> None:
    """Append ``forge.refused`` in a step of its own, after the step it is
    about was undone. If even that can't be written, the refusal still
    reaches the person: the caller raises it."""
    try:
        with database.step(connection):
            append_record(
                connection,
                scope,
                AuditEntry(
                    type=FORGE_REFUSED,
                    actor=actor,
                    data={"assignment": assignment_id, "what": "approve", "reason": reason},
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
