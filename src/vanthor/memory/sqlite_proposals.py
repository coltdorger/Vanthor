"""The SQLite side of proposed knowledge (ADR-0021, slice 4, section 18):
migration 14 in :mod:`vanthor.memory.sqlite`, in the file the queue and the
knowledge are in.

A proposal is *written* in one place only: the write that completes a
delegated task (:func:`~vanthor.memory.sqlite_agents.propose_answer`). This
store is what a person uses afterwards: it lists and shows proposals, and
records a decision.

* **Accepting is one write.** The proposal is read again under the write
  lock, its text is compared with the hash it was proposed under and with
  the hash the person was shown, the document is stored by the function
  every document is stored by
  (:func:`~vanthor.memory.sqlite_knowledge.store_document`), the proposal
  is marked, and the audit record is appended. All or none: there is no
  moment at which a model's text is retrievable and no record says who let
  it in.
* **The store cuts the chunks itself**, from the stored text. A caller
  hands in no text and no chunk, so what is stored is what was proposed.
* **A decision is final and empties the text.** An accepted text lives in
  ``documents`` (and ``vanthor knowledge remove`` takes it out again). A
  rejected one is kept nowhere. The row stays with its hash and where it
  came from, so the same text is not proposed twice.
* **Reading is separate from deciding.** ``read_only=True`` is the store
  of a command that only looks: it creates and migrates nothing, and a
  database from before migration 14 has no proposals.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from pydantic import ValidationError

from vanthor.core.errors import StorageError
from vanthor.memory.audit import (
    KNOWLEDGE_PROPOSAL_ACCEPTED,
    KNOWLEDGE_PROPOSAL_REFUSED,
    KNOWLEDGE_PROPOSAL_REJECTED,
    AuditEntry,
)
from vanthor.memory.knowledge import (
    DEFAULT_CHUNK_CHARS,
    AddOutcome,
    DocumentRecord,
    chunk_text,
    content_hash,
)
from vanthor.memory.members import same_account
from vanthor.memory.proposals import (
    Proposal,
    ProposalStatus,
    proposal_source,
    proposal_text,
    proposal_title,
    why_not_text,
)
from vanthor.memory.sqlite import DEFAULT_BUSY_TIMEOUT_SECONDS, Connection, SQLiteDatabase
from vanthor.memory.sqlite_agents import (
    PROPOSAL_VERSION,
    _moment,
    _now,
    _optional_moment,
    _stamp,
    queued_by,
    readable_version,
)
from vanthor.memory.sqlite_knowledge import find_document, store_document
from vanthor.memory.sqlite_members import four_eyes
from vanthor.memory.sqlite_security import append_record
from vanthor.memory.store import Scope

MAX_LIST_LIMIT = 1000


class FourEyesRefused(StorageError):
    """A workspace's four-eyes rule kept a proposal from being accepted by
    the account that queued the task it answers. Nothing of the acceptance
    was written. ``data`` is what the record of the refusal holds."""

    code = "four_eyes"

    def __init__(self, message: str, data: dict[str, object]) -> None:
        super().__init__(message)
        self.data = data


_HASH = re.compile(r"[0-9a-f]{64}")
_SQL_COLUMNS = (
    "id, task_id, agent_id, parent_task_id, parent_agent_id, root_task_id, text, "
    "content_hash, char_count, status, created_at, decided_at, decided_by, document_id"
)
_SQL_GET = (
    f"SELECT {_SQL_COLUMNS} FROM knowledge_proposals "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND id = ?"
)
# Oldest first: the order a person is asked in is the order the answers came.
_SQL_LIST = (
    f"SELECT {_SQL_COLUMNS} FROM knowledge_proposals "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? ORDER BY seq LIMIT ?"
)
_SQL_LIST_BY_STATUS = (
    f"SELECT {_SQL_COLUMNS} FROM knowledge_proposals "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND status = ? ORDER BY seq LIMIT ?"
)
# The one statement that decides a proposal. It names ``pending`` itself:
# a proposal is decided once, whatever the code around this checked. The
# text goes in the same statement.
_SQL_DECIDE = (
    "UPDATE knowledge_proposals SET status = ?, decided_at = ?, decided_by = ?, "
    "document_id = ?, text = '' "
    "WHERE user_id = ? AND workspace_id = ? AND id = ? AND status = 'pending'"
)


class ProposalNotPending(StorageError):
    """A decision about a proposal that is not waiting for one (any more).
    Nothing was written."""


class SQLiteProposalStore:
    """What a person does with proposals, in the SQLite file they are in.

    ``read_only=True`` is the store of a command that only looks: it creates
    and migrates nothing, and :meth:`accept` and :meth:`reject` raise.
    """

    def __init__(
        self,
        path: Path,
        *,
        busy_timeout_seconds: float = DEFAULT_BUSY_TIMEOUT_SECONDS,
        clock: Callable[[], datetime] = _now,
        document_id_factory: Callable[[], str] | None = None,
        read_only: bool = False,
    ) -> None:
        self._database = SQLiteDatabase(
            path,
            busy_timeout_seconds=busy_timeout_seconds,
            label="knowledge database",
            read_only=read_only,
        )
        self._clock = clock
        self._document_id = document_id_factory
        if not read_only:
            self._database.prepare()

    @property
    def path(self) -> Path:
        return self._database.path

    # ================================================================ reading
    def get(self, scope: Scope, proposal_id: str) -> Proposal | None:
        """One proposal, or None. Raises :class:`StorageError` for a row
        that can't be read: whoever asks is about to show or decide it."""
        with self._database.transaction(write=False) as connection:
            if readable_version(self._database, connection) < PROPOSAL_VERSION:
                return None
            return _get(connection, scope, proposal_id)

    def list(
        self, scope: Scope, *, status: ProposalStatus | None = None, limit: int = 100
    ) -> tuple[tuple[Proposal, ...], int]:
        """The proposals of ``scope``, oldest first, and how many stored
        rows could not be read. One bad row does not hide the others: it is
        counted, and the caller says so."""
        if not 1 <= limit <= MAX_LIST_LIMIT:
            raise ValueError(f"limit must be 1 to {MAX_LIST_LIMIT}")
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=False) as connection:
            if readable_version(self._database, connection) < PROPOSAL_VERSION:
                return (), 0
            rows = (
                connection.execute(_SQL_LIST, (*key, limit)).fetchall()
                if status is None
                else connection.execute(_SQL_LIST_BY_STATUS, (*key, status, limit)).fetchall()
            )
        found: list[Proposal] = []
        unreadable = 0
        for row in rows:
            try:
                found.append(_proposal(scope, row))
            except StorageError:
                unreadable += 1
        return tuple(found), unreadable

    def has_document(self, scope: Scope, proposal: Proposal) -> bool:
        """Whether the document an accepted proposal became is still
        stored. `vanthor knowledge remove` takes a document out and leaves
        the proposal's row as the record of the decision."""
        if not proposal.document_id:
            return False
        with self._database.transaction(write=False) as connection:
            found = find_document(connection, scope, proposal_source(proposal.id))
        return found is not None and found.id == proposal.document_id

    # ================================================================ deciding
    def accept(
        self,
        scope: Scope,
        proposal_id: str,
        *,
        expected_hash: str,
        actor: str,
        confirmation: str,
        title: str | None = None,
        chunk_chars: int = DEFAULT_CHUNK_CHARS,
        digest: Callable[[str], str] | None = None,
    ) -> tuple[Proposal, DocumentRecord]:
        """Turn a pending proposal into a document, by a person's decision.

        ``expected_hash`` is the SHA-256 the person was shown with the
        text. It is compared, under the write lock, with the stored hash
        *and* with the hash of the stored text: a row that was changed
        since the person read it, in either column, stores nothing.
        ``title`` is the person's own, or the harness's
        (:func:`~vanthor.memory.proposals.proposal_title`): never a
        model's. ``digest`` is what the audit record holds of the text
        (under the audit key, handed in by the command line).

        The document, the proposal's new status and the audit record are
        one transaction. Raises :class:`ProposalNotPending` for a proposal
        that was already decided, and :class:`StorageError` for one that
        does not exist or can't be used. A refusal by the four-eyes rule
        (:class:`FourEyesRefused`) leaves a record of its own.
        """
        try:
            with self._database.transaction(write=True) as connection:
                now = self._clock()
                proposal = self._pending(connection, scope, proposal_id)
                # The four-eyes rule (ADR-0024, section 9.2): where the
                # workspace has it on, the account that queued the task this
                # answer was given for does not accept it as knowledge. Asked
                # of the task that asked and of the first task of its tree: a
                # person queued one of the two. A task that is gone, or that no
                # account queued, compares with nobody.
                if four_eyes(connection, scope):
                    for asked in sorted({proposal.parent_task_id, proposal.root_task_id}):
                        by = queued_by(connection, scope, asked)
                        if same_account(actor, by):
                            raise FourEyesRefused(
                                f"proposal {proposal_id} answers task {asked}, which {by} "
                                "queued, and this workspace has the four-eyes rule on: another "
                                "account accepts it. Nothing was stored",
                                {
                                    **_provenance(proposal),
                                    "what": "accept",
                                    "reason": "four_eyes",
                                    "queued_task": asked,
                                },
                            )
                text = proposal.text
                actual = content_hash(text)
                if actual != proposal.content_hash:
                    raise StorageError(
                        f"the stored text of proposal {proposal_id} is not the text that was "
                        "proposed (its hash does not match): nothing was stored. Reject it"
                    )
                if why_not_text(text) is not None or proposal_text(text) != text:
                    # What `finish` refuses to propose is refused here again: a
                    # row from before that rule, or one somebody wrote by hand,
                    # may hold characters no terminal drew for the person.
                    raise StorageError(
                        f"the stored text of proposal {proposal_id} is not one that may be "
                        "proposed (it holds characters a terminal does not draw, or is not in a "
                        "document's form): nothing was stored. Reject it"
                    )
                if _HASH.fullmatch(expected_hash) is None or expected_hash != actual:
                    raise StorageError(
                        f"proposal {proposal_id} is not the text that was shown (another "
                        "sha256): nothing was stored. Look at it again"
                    )
                chosen = (
                    title
                    if title is not None
                    else proposal_title(proposal.agent_id, proposal.task_id)
                )
                try:
                    chunks = chunk_text(text, max_chars=chunk_chars)
                except ValueError as exc:
                    raise StorageError(str(exc)) from exc
                added = store_document(
                    connection,
                    scope,
                    source=proposal_source(proposal.id),
                    title=chosen,
                    text=text,
                    chunks=chunks,
                    digest=actual,
                    now=now,
                    **({} if self._document_id is None else {"new_id": self._document_id}),
                )
                if added.outcome is not AddOutcome.ADDED:
                    # One proposal is one document, and a proposal is decided
                    # once: a document with this source means the row was put
                    # back to pending by hand.
                    raise StorageError(
                        f"there already is a document for proposal {proposal_id}: nothing "
                        "was changed"
                    )
                decided = self._decide(
                    connection, scope, proposal, "accepted", actor, now, added.record.id
                )
                append_record(
                    connection,
                    scope,
                    AuditEntry(
                        type=KNOWLEDGE_PROPOSAL_ACCEPTED,
                        actor=actor,
                        data={
                            **_provenance(proposal),
                            "document": added.record.id,
                            "chars": len(text),
                            "chunks": len(chunks),
                            "confirmation": confirmation,
                            **_text_digest(digest, text),
                        },
                    ),
                    now,
                )
                return decided, added.record
        except FourEyesRefused as refused:
            # After the rollback, in a write of its own (decision 124).
            self._record_refusal(scope, actor, refused)
            raise

    def _record_refusal(self, scope: Scope, actor: str, refused: FourEyesRefused) -> None:
        """Append ``knowledge.proposal_refused`` in a write of its own,
        after the write it is about was undone (as Forge's ``forge.refused``
        is). If even that can't be written, the refusal still reaches the
        person: the caller raises it."""
        try:
            with self._database.transaction(write=True) as connection:
                append_record(
                    connection,
                    scope,
                    AuditEntry(type=KNOWLEDGE_PROPOSAL_REFUSED, actor=actor, data=refused.data),
                    self._clock(),
                )
        except StorageError:
            pass

    def reject(
        self,
        scope: Scope,
        proposal_id: str,
        *,
        actor: str,
        confirmation: str,
        digest: Callable[[str], str] | None = None,
    ) -> Proposal:
        """Decide that a pending proposal does not become knowledge. Its
        text is removed from the row in the same write, with the audit
        record. Raises like :meth:`accept`. A row whose text no longer
        matches its hash can still be rejected: that is how it is got rid
        of."""
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            proposal = self._pending(connection, scope, proposal_id)
            decided = self._decide(connection, scope, proposal, "rejected", actor, now, "")
            append_record(
                connection,
                scope,
                AuditEntry(
                    type=KNOWLEDGE_PROPOSAL_REJECTED,
                    actor=actor,
                    data={
                        **_provenance(proposal),
                        "confirmation": confirmation,
                        **_text_digest(digest, proposal.text),
                    },
                ),
                now,
            )
            return decided

    def _pending(self, connection: Connection, scope: Scope, proposal_id: str) -> Proposal:
        proposal = _get(connection, scope, proposal_id)
        if proposal is None:
            raise StorageError(f"there is no proposal {proposal_id} for {scope}")
        if proposal.status != "pending":
            raise ProposalNotPending(
                f"proposal {proposal_id} was already {proposal.status}: a proposal is decided once"
            )
        return proposal

    def _decide(
        self,
        connection: Connection,
        scope: Scope,
        proposal: Proposal,
        status: ProposalStatus,
        actor: str,
        now: datetime,
        document_id: str,
    ) -> Proposal:
        changed = connection.execute(
            _SQL_DECIDE,
            (
                status,
                _stamp(now),
                actor,
                document_id,
                scope.user_id,
                scope.workspace_id,
                proposal.id,
            ),
        ).rowcount
        if changed != 1:  # pragma: no cover - it was pending under this write lock
            raise ProposalNotPending(f"proposal {proposal.id} is not waiting for a decision")
        after = _get(connection, scope, proposal.id)
        if after is None:  # pragma: no cover - it was written in this transaction
            raise StorageError(f"proposal {proposal.id} disappeared while it was decided")
        return after


def _provenance(proposal: Proposal) -> dict[str, object]:
    """Where a proposal came from, as an audit record holds it."""
    return {
        "proposal": proposal.id,
        "task": proposal.task_id,
        "agent": proposal.agent_id,
        "for_task": proposal.parent_task_id,
        "for_agent": proposal.parent_agent_id,
        "root_task": proposal.root_task_id,
    }


def _text_digest(digest: Callable[[str], str] | None, text: str) -> dict[str, object]:
    made = "" if digest is None else digest(text)
    return {"text_digest": made[:128]} if made else {}


def _get(connection: Connection, scope: Scope, proposal_id: str) -> Proposal | None:
    row = connection.execute(_SQL_GET, (scope.user_id, scope.workspace_id, proposal_id)).fetchone()
    return None if row is None else _proposal(scope, row)


def _proposal(scope: Scope, row: tuple[object, ...]) -> Proposal:
    what = f"the stored proposal {row[0]}"
    try:
        return Proposal(
            id=str(row[0]),
            scope=scope,
            task_id=str(row[1]),
            agent_id=str(row[2]),
            parent_task_id=str(row[3]),
            parent_agent_id=str(row[4]),
            root_task_id=str(row[5]),
            text=row[6],  # type: ignore[arg-type]  # validated by the model
            content_hash=str(row[7]),
            char_count=row[8],  # type: ignore[arg-type]
            status=row[9],  # type: ignore[arg-type]
            created_at=_moment(row[10], what),
            decided_at=_optional_moment(row[11], what),
            decided_by=str(row[12]),
            document_id=str(row[13]),
        )
    except ValidationError as exc:
        raise StorageError(f"{what} is not valid and can't be used") from exc
