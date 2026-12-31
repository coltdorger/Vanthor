"""The assistant's memory in SQLite (ADR-0024, sections 14.9 and 19).

The only module with a statement for the ``assistant_*`` tables, and the
only one with a ``DELETE`` for them. Only ``cli/chat.py``,
``cli/chat_tools.py`` and ``cli/memory.py`` import it: the worker,
``vanthor run``, ``forge/`` and ``agents/`` name nothing of it
(``tests/security/test_assistant_gate.py``).

The connection rules are :mod:`vanthor.memory.sqlite`'s: one connection per
operation, explicit transactions, bound parameters only, the scope in every
key and every statement.

What is specific here:

* **Every write that a person or a model caused has its audit record in the
  same transaction**, and the record holds a keyed digest of a text and
  never the text (``digest`` is handed in: the key is the CLI's).
* **Delete means the rows are gone**: the text, and every embedding of it,
  in one transaction with the record that says something was deleted.
* **The search is computed here in the process**
  (:func:`vanthor.memory.assistant.rank_by_words`), over the rows of one
  scope, and for old turns of one session. There is no index beside the
  rows, so nothing can outlive a delete.
* **Recall is searched only by the session it came from**: every statement
  that reads ``assistant_pieces`` names the session.
"""

from __future__ import annotations

import math
import sys
import uuid
from array import array
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError

from vanthor.core.errors import SessionConflict, StorageError
from vanthor.memory.assistant import (
    EXTERNAL_KINDS,
    MAX_FACT_CHARS,
    MAX_FACTS,
    MAX_MODEL_NAME_CHARS,
    MAX_SCANNED_ROWS,
    MAX_SUMMARY_CHARS,
    MAX_TARGETS,
    MAX_VECTOR_DIMENSIONS,
    Fact,
    FactOrigin,
    Found,
    Handoff,
    Inventory,
    NewPiece,
    Piece,
    Summary,
    Target,
    TargetKind,
    rank_by_words,
)
from vanthor.memory.audit import (
    ASSISTANT_DISPATCH_SIMULATED,
    ASSISTANT_FACT_STORED,
    ASSISTANT_HANDOFF,
    ASSISTANT_MEMORY_EDITED,
    ASSISTANT_MEMORY_FORGOTTEN,
    ASSISTANT_MEMORY_PINNED,
    ASSISTANT_SUMMARY_STORED,
    ASSISTANT_TARGET_ALLOWED,
    ASSISTANT_TARGET_REMOVED,
    AuditEntry,
)
from vanthor.memory.knowledge import ChunkVector
from vanthor.memory.sqlite import (
    DEFAULT_BUSY_TIMEOUT_SECONDS,
    Connection,
    SQLiteDatabase,
    delete_session_at,
    session_revision,
)
from vanthor.memory.sqlite_security import append_record
from vanthor.memory.store import Scope

# The schema version from which the assistant's tables exist.
ASSISTANT_VERSION = 22
# The schema version from which a summary mark has an anchor and a recalled
# piece a role (migration 23, ADR-0024 section 19.10). A store that only
# looks reads a version 22 database as it is: every piece without a role.
ANCHOR_VERSION = 23
_FLOAT_BYTES = 4
_TABLE_EXISTS = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?"
_SCOPE = "user_id = ? AND workspace_id = ?"

_FACT_COLUMNS = "id, text, pinned, origin, created_at, updated_at"
_SQL_FACTS = (
    f"SELECT {_FACT_COLUMNS} FROM assistant_facts WHERE {_SCOPE} "  # noqa: S608 - constants only
    "ORDER BY created_at DESC, id LIMIT ?"
)
_SQL_FACT = f"SELECT {_FACT_COLUMNS} FROM assistant_facts WHERE {_SCOPE} AND id = ?"  # noqa: S608
_SQL_COUNT_FACTS = f"SELECT COUNT(*) FROM assistant_facts WHERE {_SCOPE}"  # noqa: S608
_SQL_INSERT_FACT = (
    "INSERT INTO assistant_facts (user_id, workspace_id, id, text, pinned, origin, "
    "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
)
_SQL_EDIT_FACT = f"UPDATE assistant_facts SET text = ?, updated_at = ? WHERE {_SCOPE} AND id = ?"  # noqa: S608
_SQL_PIN_FACT = f"UPDATE assistant_facts SET pinned = ?, updated_at = ? WHERE {_SCOPE} AND id = ?"  # noqa: S608
_SQL_DELETE_FACT = f"DELETE FROM assistant_facts WHERE {_SCOPE} AND id = ?"  # noqa: S608

_SUMMARY_COLUMNS = (
    "id, session_id, first_position, last_position, covers_from, covers_to, level, text, "
    "edited, created_at"
)
_SQL_SUMMARIES = (
    f"SELECT {_SUMMARY_COLUMNS} FROM assistant_summaries WHERE {_SCOPE} "  # noqa: S608
    "ORDER BY session_id, first_position DESC, id"
)
_SQL_SESSION_SUMMARIES = (
    f"SELECT {_SUMMARY_COLUMNS} FROM assistant_summaries "  # noqa: S608 - constants only
    f"WHERE {_SCOPE} AND session_id = ? ORDER BY first_position DESC, id"
)
_SQL_SUMMARY = f"SELECT {_SUMMARY_COLUMNS} FROM assistant_summaries WHERE {_SCOPE} AND id = ?"  # noqa: S608
_SQL_INSERT_SUMMARY = (
    "INSERT INTO assistant_summaries (user_id, workspace_id, id, session_id, first_position, "
    "last_position, covers_from, covers_to, level, text, edited, created_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)"
)
_SQL_EDIT_SUMMARY = f"UPDATE assistant_summaries SET text = ?, edited = 1 WHERE {_SCOPE} AND id = ?"  # noqa: S608
_SQL_DELETE_SUMMARY = f"DELETE FROM assistant_summaries WHERE {_SCOPE} AND id = ?"  # noqa: S608
_SQL_DELETE_SESSION_SUMMARIES = f"DELETE FROM assistant_summaries WHERE {_SCOPE} AND session_id = ?"  # noqa: S608

# Every statement that reads a recalled piece names its session.
_PIECE_COLUMNS = "id, session_id, position, said_at, text, role"
_PIECE_COLUMNS_22 = "id, session_id, position, said_at, text, '' AS role"
_SQL_SESSION_PIECES = (
    "SELECT {columns} FROM assistant_pieces "  # noqa: S608 - the two constants above
    f"WHERE {_SCOPE} AND session_id = ? ORDER BY position DESC, id LIMIT ?"
)
_SQL_PIECE = (
    "SELECT {columns} FROM assistant_pieces "  # noqa: S608 - the two constants above
    f"WHERE {_SCOPE} AND session_id = ? AND id = ?"
)
_SQL_INSERT_PIECE = (
    "INSERT INTO assistant_pieces (user_id, workspace_id, id, session_id, position, said_at, "
    "text, role) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
)
# The recalled pieces of the turns one summary covered: for a person who
# forgets that summary (decision 101). Their embeddings first.
_SQL_DELETE_RANGE_PIECE_VECTORS = (
    f"DELETE FROM assistant_vectors WHERE {_SCOPE} AND kind = 'turn' AND ref_id IN "  # noqa: S608
    f"(SELECT id FROM assistant_pieces WHERE {_SCOPE} AND session_id = ? "
    "AND position BETWEEN ? AND ?)"
)
_SQL_DELETE_RANGE_PIECES = (
    f"DELETE FROM assistant_pieces WHERE {_SCOPE} AND session_id = ? "  # noqa: S608
    "AND position BETWEEN ? AND ?"
)
_SQL_COUNT_PIECES = f"SELECT COUNT(*) FROM assistant_pieces WHERE {_SCOPE} AND session_id = ?"  # noqa: S608
_SQL_DELETE_SESSION_PIECES = f"DELETE FROM assistant_pieces WHERE {_SCOPE} AND session_id = ?"  # noqa: S608
_SQL_DELETE_SESSION_PIECE_VECTORS = (
    f"DELETE FROM assistant_vectors WHERE {_SCOPE} AND kind = 'turn' AND ref_id IN "  # noqa: S608
    f"(SELECT id FROM assistant_pieces WHERE {_SCOPE} AND session_id = ?)"
)

_SQL_PROGRESS = (
    f"SELECT summarised_through, anchor FROM assistant_progress WHERE {_SCOPE} AND session_id = ?"  # noqa: S608
)
_SQL_PROGRESS_22 = (
    "SELECT summarised_through, '' AS anchor FROM assistant_progress "  # noqa: S608
    f"WHERE {_SCOPE} AND session_id = ?"
)
_SQL_SET_PROGRESS = (
    "INSERT INTO assistant_progress (user_id, workspace_id, session_id, summarised_through, "
    "anchor) VALUES (?, ?, ?, ?, ?) ON CONFLICT (user_id, workspace_id, session_id) "
    "DO UPDATE SET summarised_through = excluded.summarised_through, anchor = excluded.anchor"
)
_SQL_PROGRESS_SESSIONS = (
    f"SELECT session_id FROM assistant_progress WHERE {_SCOPE} ORDER BY session_id"  # noqa: S608
)
_SQL_DELETE_PROGRESS = f"DELETE FROM assistant_progress WHERE {_SCOPE} AND session_id = ?"  # noqa: S608

_SQL_PUT_VECTOR = (
    "INSERT INTO assistant_vectors (user_id, workspace_id, kind, ref_id, model, dimensions, "
    "vector) VALUES (?, ?, ?, ?, ?, ?, ?) "
    "ON CONFLICT (user_id, workspace_id, kind, ref_id, model) "
    "DO UPDATE SET dimensions = excluded.dimensions, vector = excluded.vector"
)
_SQL_VECTORS = (
    f"SELECT kind, ref_id, dimensions, vector FROM assistant_vectors WHERE {_SCOPE} AND model = ?"  # noqa: S608
)
_SQL_COUNT_VECTORS = f"SELECT COUNT(*) FROM assistant_vectors WHERE {_SCOPE}"  # noqa: S608
_SQL_DELETE_VECTORS = f"DELETE FROM assistant_vectors WHERE {_SCOPE} AND kind = ? AND ref_id = ?"  # noqa: S608

_TARGET_COLUMNS = "name, kind, added_at, added_by"
_SQL_TARGETS = f"SELECT {_TARGET_COLUMNS} FROM assistant_targets WHERE {_SCOPE} ORDER BY name"  # noqa: S608
_SQL_INSERT_TARGET = (
    "INSERT INTO assistant_targets (user_id, workspace_id, name, kind, added_at, added_by) "
    "VALUES (?, ?, ?, ?, ?, ?)"
)
_SQL_DELETE_TARGET = f"DELETE FROM assistant_targets WHERE {_SCOPE} AND name = ?"  # noqa: S608

_HANDOFF_COLUMNS = (
    "id, session_id, kind, target, task_id, objective, acknowledgement, created_at, "
    "created_by, reported_at"
)
_SQL_HANDOFFS = (
    f"SELECT {_HANDOFF_COLUMNS} FROM assistant_handoffs "  # noqa: S608 - constants only
    f"WHERE {_SCOPE} AND session_id = ? ORDER BY created_at DESC, id LIMIT ?"
)
_SQL_INSERT_HANDOFF = (
    "INSERT INTO assistant_handoffs (user_id, workspace_id, id, session_id, kind, target, "
    "task_id, objective, acknowledgement, created_at, created_by) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
# Once: the statement names the state it leaves.
_SQL_REPORT_HANDOFF = (
    f"UPDATE assistant_handoffs SET reported_at = ? WHERE {_SCOPE} AND id = ? "  # noqa: S608
    "AND reported_at IS NULL"
)
_SQL_COUNT_HANDOFFS = f"SELECT COUNT(*) FROM assistant_handoffs WHERE {_SCOPE} AND session_id = ?"  # noqa: S608
_SQL_DELETE_SESSION_HANDOFFS = f"DELETE FROM assistant_handoffs WHERE {_SCOPE} AND session_id = ?"  # noqa: S608

Digest = Callable[[str], str]


def _now() -> datetime:
    return datetime.now(UTC)


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


def _moment(value: object) -> datetime:
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        raise StorageError("a stored row of the assistant has no readable date") from None
    if moment.tzinfo is None:
        raise StorageError("a stored row of the assistant has no readable date")
    return moment


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def has_assistant_tables(path: Path) -> bool:
    """Whether the database at ``path`` has the assistant's tables. Changes
    nothing: no file is created and no migration runs."""
    if not path.is_file():
        return False
    database = SQLiteDatabase(path, label="assistant database", read_only=True)
    with database.transaction(write=False) as connection:
        return connection.execute(_TABLE_EXISTS, ("assistant_facts",)).fetchone() is not None


class SQLiteAssistantStore:
    """Facts, summaries, recalled pieces, the allow list and the hand-offs.

    ``read_only=True`` is the store of a command that only looks: it creates
    and migrates nothing and every write raises. Ask
    :func:`has_assistant_tables` first.
    """

    def __init__(
        self,
        path: Path,
        *,
        busy_timeout_seconds: float = DEFAULT_BUSY_TIMEOUT_SECONDS,
        read_only: bool = False,
        digest: Digest | None = None,
    ) -> None:
        self._database = SQLiteDatabase(
            path,
            busy_timeout_seconds=busy_timeout_seconds,
            label="assistant database",
            read_only=read_only,
        )
        self._digest = digest
        # A store that only looks may be shown a version 22 database: its
        # pieces have no role and its marks no anchor (ANCHOR_VERSION).
        current = True
        if not read_only:
            self._database.prepare()
        else:
            with self._database.transaction(write=False) as connection:
                (version,) = connection.execute("PRAGMA user_version").fetchone()
            current = int(version) >= ANCHOR_VERSION
        columns = _PIECE_COLUMNS if current else _PIECE_COLUMNS_22
        self._sql_session_pieces = _SQL_SESSION_PIECES.format(columns=columns)
        self._sql_piece = _SQL_PIECE.format(columns=columns)
        self._sql_progress = _SQL_PROGRESS if current else _SQL_PROGRESS_22

    @property
    def path(self) -> Path:
        return self._database.path

    def _audit(
        self,
        connection: Connection,
        scope: Scope,
        type_: str,
        actor: str,
        now: datetime,
        *,
        text: str | None = None,
        **data: object,
    ) -> None:
        if text is not None:
            data["chars"] = len(text)
            made = "" if self._digest is None else self._digest(text)
            if made:
                data["text_digest"] = made[:128]
        append_record(connection, scope, AuditEntry(type=type_, actor=actor, data=data), now)

    # ================================================================ facts
    def add_fact(
        self, scope: Scope, text: str, *, origin: FactOrigin, actor: str, pinned: bool = False
    ) -> Fact:
        """Store ``text`` exactly as given. The caller has shown it to a
        person, or the person typed it."""
        if not text.strip() or len(text) > MAX_FACT_CHARS:
            raise StorageError(f"a fact must be 1 to {MAX_FACT_CHARS} characters")
        key, now, fact_id = (scope.user_id, scope.workspace_id), _now(), _new_id("fct")
        with self._database.transaction(write=True) as connection:
            (count,) = connection.execute(_SQL_COUNT_FACTS, key).fetchone()
            if int(count) >= MAX_FACTS:
                raise StorageError(
                    f"{scope} already has {MAX_FACTS} facts, which is the most a workspace "
                    "holds: `vanthor memory forget ID` makes room"
                )
            stamp = _stamp(now)
            connection.execute(
                _SQL_INSERT_FACT, (*key, fact_id, text, int(pinned), origin, stamp, stamp)
            )
            self._audit(
                connection,
                scope,
                ASSISTANT_FACT_STORED,
                actor,
                now,
                text=text,
                fact=fact_id,
                origin=origin,
            )
        return Fact(
            id=fact_id, text=text, pinned=pinned, origin=origin, created_at=now, updated_at=now
        )

    def list_facts(self, scope: Scope, *, limit: int = MAX_FACTS) -> tuple[Fact, ...]:
        with self._database.transaction(write=False) as connection:
            rows = connection.execute(
                _SQL_FACTS, (scope.user_id, scope.workspace_id, limit)
            ).fetchall()
        return tuple(_fact(row) for row in rows)

    def get_fact(self, scope: Scope, fact_id: str) -> Fact | None:
        with self._database.transaction(write=False) as connection:
            row = connection.execute(
                _SQL_FACT, (scope.user_id, scope.workspace_id, fact_id)
            ).fetchone()
        return None if row is None else _fact(row)

    def edit_fact(self, scope: Scope, fact_id: str, text: str, *, actor: str) -> bool:
        """Replace a fact's text with a person's. Its embeddings go with the
        old text: a vector must never outlive the text it describes."""
        if not text.strip() or len(text) > MAX_FACT_CHARS:
            raise StorageError(f"a fact must be 1 to {MAX_FACT_CHARS} characters")
        key, now = (scope.user_id, scope.workspace_id), _now()
        with self._database.transaction(write=True) as connection:
            changed = connection.execute(_SQL_EDIT_FACT, (text, _stamp(now), *key, fact_id))
            if changed.rowcount != 1:
                return False
            connection.execute(_SQL_DELETE_VECTORS, (*key, "fact", fact_id))
            self._audit(
                connection, scope, ASSISTANT_MEMORY_EDITED, actor, now, text=text, fact=fact_id
            )
        return True

    def pin_fact(self, scope: Scope, fact_id: str, pinned: bool, *, actor: str) -> bool:
        key, now = (scope.user_id, scope.workspace_id), _now()
        with self._database.transaction(write=True) as connection:
            changed = connection.execute(_SQL_PIN_FACT, (int(pinned), _stamp(now), *key, fact_id))
            if changed.rowcount != 1:
                return False
            self._audit(
                connection, scope, ASSISTANT_MEMORY_PINNED, actor, now, fact=fact_id, pinned=pinned
            )
        return True

    def forget_fact(self, scope: Scope, fact_id: str, *, actor: str) -> bool:
        key, now = (scope.user_id, scope.workspace_id), _now()
        with self._database.transaction(write=True) as connection:
            row = connection.execute(_SQL_FACT, (*key, fact_id)).fetchone()
            if row is None:
                return False
            connection.execute(_SQL_DELETE_VECTORS, (*key, "fact", fact_id))
            connection.execute(_SQL_DELETE_FACT, (*key, fact_id))
            self._audit(
                connection,
                scope,
                ASSISTANT_MEMORY_FORGOTTEN,
                actor,
                now,
                text=str(row[1]),
                kind="fact",
                id=fact_id,
            )
        return True

    # ================================================================ summaries
    def list_summaries(self, scope: Scope, session_id: str | None = None) -> tuple[Summary, ...]:
        """Newest range first. Of one session, or of every session of the
        scope (for ``vanthor memory list``)."""
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=False) as connection:
            rows = (
                connection.execute(_SQL_SUMMARIES, key).fetchall()
                if session_id is None
                else connection.execute(_SQL_SESSION_SUMMARIES, (*key, session_id)).fetchall()
            )
        return tuple(_summary(row) for row in rows)

    def get_summary(self, scope: Scope, summary_id: str) -> Summary | None:
        with self._database.transaction(write=False) as connection:
            row = connection.execute(
                _SQL_SUMMARY, (scope.user_id, scope.workspace_id, summary_id)
            ).fetchone()
        return None if row is None else _summary(row)

    def sessions_with_memory(self, scope: Scope) -> tuple[str, ...]:
        """The sessions of ``scope`` something was ever summarised of."""
        with self._database.transaction(write=False) as connection:
            rows = connection.execute(
                _SQL_PROGRESS_SESSIONS, (scope.user_id, scope.workspace_id)
            ).fetchall()
        return tuple(str(row[0]) for row in rows)

    def summarised_through(self, scope: Scope, session_id: str) -> int:
        """The position after the last message a summary of this session
        covers: 0 when nothing was summarised."""
        return self.summary_mark(scope, session_id)[0]

    def summary_mark(self, scope: Scope, session_id: str) -> tuple[int, str]:
        """How far this session is summarised, and the anchor that was
        stored with it: what the caller said identifies the last message a
        summary covers (decision 95). ``(0, "")`` when nothing was
        summarised, and an empty anchor for a mark written before anchors
        existed."""
        with self._database.transaction(write=False) as connection:
            row = connection.execute(
                self._sql_progress, (scope.user_id, scope.workspace_id, session_id)
            ).fetchone()
        return (0, "") if row is None else (int(row[0]), str(row[1]))

    def store_summary(
        self,
        scope: Scope,
        session_id: str,
        *,
        text: str,
        first_position: int,
        last_position: int,
        covers_from: datetime,
        covers_to: datetime,
        pieces: Sequence[NewPiece],
        actor: str,
        revision: str,
        anchor: str = "",
    ) -> tuple[Summary, tuple[Piece, ...]]:
        """One summary of a range of turns, the recalled pieces of the same
        turns, and how far the session is summarised now: all or none.

        ``revision`` is the session's revision when the turns were read.
        Writing a summary takes a model seconds, and the conversation can be
        forgotten or rewound in them: if the session is not at that revision
        any more, :class:`~vanthor.core.errors.SessionConflict` is raised and
        nothing is stored, so no text of deleted turns comes back as their
        memory. The same if turns from ``first_position`` on were summarised
        meanwhile: a turn is summarised once.

        ``anchor`` is stored with the mark and handed back by
        :meth:`summary_mark`: the caller's digest of the identity of the
        message at ``last_position``. This store only keeps it.

        ``text`` was written by a model and cleaned of secrets by the
        caller. It is cut here to its bound, never extended.
        """
        text = text[:MAX_SUMMARY_CHARS]
        if not text.strip():
            raise StorageError("a summary must not be empty")
        key, now, summary_id = (scope.user_id, scope.workspace_id), _now(), _new_id("sum")
        stored: list[Piece] = []
        with self._database.transaction(write=True) as connection:
            if session_revision(connection, scope, session_id) != revision:
                raise SessionConflict(
                    f"session {session_id} changed while it was being summarised: "
                    "a summary of what it was is not stored"
                )
            # Two windows on one conversation can ask a model about the same
            # turns. The revision doesn't tell them apart: a summary is not
            # a turn. The first one to write is the one that is kept.
            progress = connection.execute(self._sql_progress, (*key, session_id)).fetchone()
            if progress is not None and int(progress[0]) > first_position:
                raise SessionConflict(
                    f"these turns of session {session_id} were summarised meanwhile: "
                    "a second summary of them is not stored"
                )
            connection.execute(
                _SQL_INSERT_SUMMARY,
                (
                    *key,
                    summary_id,
                    session_id,
                    first_position,
                    last_position,
                    _stamp(covers_from),
                    _stamp(covers_to),
                    1,
                    text,
                    _stamp(now),
                ),
            )
            for piece in pieces:
                piece_id = _new_id("trn")
                connection.execute(
                    _SQL_INSERT_PIECE,
                    (
                        *key,
                        piece_id,
                        session_id,
                        piece.position,
                        _stamp(piece.said_at),
                        piece.text,
                        piece.role,
                    ),
                )
                stored.append(
                    Piece(
                        id=piece_id,
                        session_id=session_id,
                        position=piece.position,
                        said_at=piece.said_at,
                        text=piece.text,
                        role=piece.role,
                    )
                )
            connection.execute(
                _SQL_SET_PROGRESS, (*key, session_id, last_position + 1, anchor[:128])
            )
            self._audit(
                connection,
                scope,
                ASSISTANT_SUMMARY_STORED,
                actor,
                now,
                text=text,
                summary=summary_id,
                session=session_id,
                level=1,
                pieces=len(stored),
            )
        summary = Summary(
            id=summary_id,
            session_id=session_id,
            first_position=first_position,
            last_position=last_position,
            covers_from=covers_from,
            covers_to=covers_to,
            text=text,
            created_at=now,
        )
        return summary, tuple(stored)

    def merge_summaries(
        self, scope: Scope, merged: Sequence[Summary], *, text: str, actor: str
    ) -> Summary:
        """Replace ``merged`` (summaries of one session) by one summary of
        them, one level vaguer: all or none. Refused when one of them was
        changed or deleted since it was read."""
        text = text[:MAX_SUMMARY_CHARS]
        if len(merged) < 2 or not text.strip():
            raise StorageError("a summary of summaries needs two or more, and a text")
        key, now, summary_id = (scope.user_id, scope.workspace_id), _now(), _new_id("sum")
        session_id = merged[0].session_id
        level = max(item.level for item in merged) + 1
        first = min(item.first_position for item in merged)
        last = max(item.last_position for item in merged)
        covers_from = min(item.covers_from for item in merged)
        covers_to = max(item.covers_to for item in merged)
        with self._database.transaction(write=True) as connection:
            for item in merged:
                row = connection.execute(_SQL_SUMMARY, (*key, item.id)).fetchone()
                if row is None or _summary(row) != item:
                    raise StorageError(
                        f"summary {item.id} was changed while it was being summarised: "
                        "nothing was replaced"
                    )
                connection.execute(_SQL_DELETE_SUMMARY, (*key, item.id))
            connection.execute(
                _SQL_INSERT_SUMMARY,
                (
                    *key,
                    summary_id,
                    session_id,
                    first,
                    last,
                    _stamp(covers_from),
                    _stamp(covers_to),
                    level,
                    text,
                    _stamp(now),
                ),
            )
            self._audit(
                connection,
                scope,
                ASSISTANT_SUMMARY_STORED,
                actor,
                now,
                text=text,
                summary=summary_id,
                session=session_id,
                level=level,
                replaced=len(merged),
            )
        return Summary(
            id=summary_id,
            session_id=session_id,
            first_position=first,
            last_position=last,
            covers_from=covers_from,
            covers_to=covers_to,
            level=level,
            text=text,
            created_at=now,
        )

    def edit_summary(self, scope: Scope, summary_id: str, text: str, *, actor: str) -> bool:
        if not text.strip() or len(text) > MAX_SUMMARY_CHARS:
            raise StorageError(f"a summary must be 1 to {MAX_SUMMARY_CHARS} characters")
        key, now = (scope.user_id, scope.workspace_id), _now()
        with self._database.transaction(write=True) as connection:
            changed = connection.execute(_SQL_EDIT_SUMMARY, (text, *key, summary_id))
            if changed.rowcount != 1:
                return False
            self._audit(
                connection,
                scope,
                ASSISTANT_MEMORY_EDITED,
                actor,
                now,
                text=text,
                summary=summary_id,
            )
        return True

    def forget_summary(self, scope: Scope, summary_id: str, *, actor: str) -> int | None:
        """Delete one summary, and the recalled pieces (with their
        embeddings) of the turns it covered: everything the assistant made
        of that range is gone in one transaction (decision 101). Returns how
        many pieces went, or None when there is no such summary.

        The turns themselves are the session store's and stay, and they
        stay summarised: they are not summarised a second time."""
        key, now = (scope.user_id, scope.workspace_id), _now()
        with self._database.transaction(write=True) as connection:
            row = connection.execute(_SQL_SUMMARY, (*key, summary_id)).fetchone()
            if row is None:
                return None
            found = _summary(row)
            covered = (found.session_id, found.first_position, found.last_position)
            connection.execute(_SQL_DELETE_RANGE_PIECE_VECTORS, (*key, *key, *covered))
            pieces = connection.execute(_SQL_DELETE_RANGE_PIECES, (*key, *covered)).rowcount
            connection.execute(_SQL_DELETE_SUMMARY, (*key, summary_id))
            self._audit(
                connection,
                scope,
                ASSISTANT_MEMORY_FORGOTTEN,
                actor,
                now,
                text=found.text,
                kind="summary",
                id=summary_id,
                pieces=pieces,
            )
        return int(pieces)

    def forget_session(
        self, scope: Scope, session_id: str, *, actor: str, revision: str
    ) -> dict[str, int]:
        """One conversation, deleted whole: its turns, and everything
        remembered *of it* (its summaries, its recalled pieces with their
        embeddings, how far it was summarised and its hand-off rows). Facts
        are the workspace's and stay.

        **One write transaction.** The turns are the session store's rows
        and the rest is this store's, and they are in one file, so they are
        deleted together with the audit record or not at all. Two writes
        (the memory, then the turns) could be parted by a crash or by a chat
        that summarised again in between, and either way something outlived
        what it was made from.

        ``revision`` is the session's revision as the person was shown it
        (:data:`~vanthor.memory.store.NO_REVISION` if only its memory was
        left). If the session is not at that revision any more,
        :class:`~vanthor.core.errors.SessionConflict` is raised and nothing
        is deleted.
        """
        key, now = (scope.user_id, scope.workspace_id), _now()
        with self._database.transaction(write=True) as connection:
            # First, and before any row of this store is touched: this is
            # the statement that can refuse.
            messages = delete_session_at(connection, scope, session_id, revision=revision)
            connection.execute(_SQL_DELETE_SESSION_PIECE_VECTORS, (*key, *key, session_id))
            gone = {
                "messages": messages,
                "summaries": connection.execute(
                    _SQL_DELETE_SESSION_SUMMARIES, (*key, session_id)
                ).rowcount,
                "pieces": connection.execute(
                    _SQL_DELETE_SESSION_PIECES, (*key, session_id)
                ).rowcount,
                "handoffs": connection.execute(
                    _SQL_DELETE_SESSION_HANDOFFS, (*key, session_id)
                ).rowcount,
            }
            connection.execute(_SQL_DELETE_PROGRESS, (*key, session_id))
            self._audit(
                connection,
                scope,
                ASSISTANT_MEMORY_FORGOTTEN,
                actor,
                now,
                kind="session",
                id=session_id,
                messages=gone["messages"],
                summaries=gone["summaries"],
                pieces=gone["pieces"],
                handoffs=gone["handoffs"],
            )
        return gone

    # ================================================================ recall
    def pieces(
        self, scope: Scope, session_id: str, *, limit: int = MAX_SCANNED_ROWS
    ) -> tuple[Piece, ...]:
        with self._database.transaction(write=False) as connection:
            rows = connection.execute(
                self._sql_session_pieces, (scope.user_id, scope.workspace_id, session_id, limit)
            ).fetchall()
        return tuple(_piece(row) for row in rows)

    def search(
        self, scope: Scope, session_id: str, terms: Sequence[str], *, limit: int = 20
    ) -> tuple[Found, ...]:
        """The facts of ``scope`` that are not pinned (a pinned fact is
        always sent) and the recalled pieces of ``session_id`` that share a
        word with ``terms``, best first."""
        facts = {fact.id: fact for fact in self.list_facts(scope) if not fact.pinned}
        pieces = {piece.id: piece for piece in self.pieces(scope, session_id)}
        rows = [(key, fact.text) for key, fact in facts.items()]
        rows += [(key, piece.text) for key, piece in pieces.items()]
        found: list[Found] = []
        for rank, (key, score) in enumerate(rank_by_words(terms, rows, limit=limit), start=1):
            if key in facts:
                fact = facts[key]
                found.append(
                    Found(
                        kind="fact",
                        id=key,
                        text=fact.text,
                        when=fact.created_at,
                        score=score,
                        lexical_rank=rank,
                    )
                )
            else:
                piece = pieces[key]
                found.append(
                    Found(
                        kind="turn",
                        id=key,
                        text=piece.text,
                        when=piece.said_at,
                        score=score,
                        lexical_rank=rank,
                        role=piece.role,
                    )
                )
        return tuple(found)

    def get_found(self, scope: Scope, session_id: str, ref_id: str) -> Found | None:
        """One fact, or one recalled piece of ``session_id``, by its ID."""
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=False) as connection:
            fact = connection.execute(_SQL_FACT, (*key, ref_id)).fetchone()
            piece = (
                connection.execute(self._sql_piece, (*key, session_id, ref_id)).fetchone()
                if fact is None
                else None
            )
        if fact is not None:
            made = _fact(fact)
            return Found(kind="fact", id=made.id, text=made.text, when=made.created_at, score=0.0)
        if piece is not None:
            old = _piece(piece)
            return Found(
                kind="turn", id=old.id, text=old.text, when=old.said_at, score=0.0, role=old.role
            )
        return None

    def put_vector(
        self, scope: Scope, kind: str, ref_id: str, *, model: str, vector: Sequence[float]
    ) -> None:
        """Store the embedding of one fact or one recalled piece. Refused
        when its text is not there (any more)."""
        if kind not in {"fact", "turn"}:
            raise ValueError("kind must be fact or turn")
        if not model or len(model) > MAX_MODEL_NAME_CHARS:
            raise ValueError("an embedding needs the name of its model")
        blob = _encode_vector(vector)
        key = (scope.user_id, scope.workspace_id)
        exists = (
            f"SELECT 1 FROM assistant_facts WHERE {_SCOPE} AND id = ?"  # noqa: S608
            if kind == "fact"
            else f"SELECT 1 FROM assistant_pieces WHERE {_SCOPE} AND id = ?"  # noqa: S608
        )
        with self._database.transaction(write=True) as connection:
            if connection.execute(exists, (*key, ref_id)).fetchone() is None:
                raise StorageError("the text this embedding describes is not stored any more")
            connection.execute(_SQL_PUT_VECTOR, (*key, kind, ref_id, model, len(vector), blob))

    def load_vectors(self, scope: Scope, session_id: str, *, model: str) -> tuple[ChunkVector, ...]:
        """The embeddings ``model`` computed for this scope's facts that are
        not pinned and for ``session_id``'s recalled pieces. Never another
        session's: the IDs are checked against what a search may return."""
        allowed = {fact.id for fact in self.list_facts(scope) if not fact.pinned}
        allowed |= {piece.id for piece in self.pieces(scope, session_id)}
        with self._database.transaction(write=False) as connection:
            rows = connection.execute(
                _SQL_VECTORS, (scope.user_id, scope.workspace_id, model)
            ).fetchall()
        return tuple(
            ChunkVector(document_id=str(row[1]), position=0, vector=_decode_vector(row[3], row[2]))
            for row in rows
            if str(row[1]) in allowed
        )

    # ================================================================ targets
    def list_targets(self, scope: Scope) -> tuple[Target, ...]:
        with self._database.transaction(write=False) as connection:
            rows = connection.execute(_SQL_TARGETS, (scope.user_id, scope.workspace_id)).fetchall()
        return tuple(_target(row) for row in rows)

    def allow_target(self, scope: Scope, name: str, kind: TargetKind, *, actor: str) -> bool:
        """Put ``name`` on the list ``hand_off`` may hand to. False: it was
        there. An external kind's name is only ever an external target."""
        if (kind == "external") != (name in EXTERNAL_KINDS):
            raise StorageError(
                f"{', '.join(EXTERNAL_KINDS)} are the external kinds, and only they: an agent "
                "with one of those names can't be allowed"
            )
        key, now = (scope.user_id, scope.workspace_id), _now()
        with self._database.transaction(write=True) as connection:
            present = connection.execute(_SQL_TARGETS, key).fetchall()
            if any(str(row[0]) == name for row in present):
                return False
            if len(present) >= MAX_TARGETS:
                raise StorageError(f"at most {MAX_TARGETS} names may be allowed for a workspace")
            connection.execute(_SQL_INSERT_TARGET, (*key, name, kind, _stamp(now), actor))
            self._audit(
                connection, scope, ASSISTANT_TARGET_ALLOWED, actor, now, target=name, kind=kind
            )
        return True

    def remove_target(self, scope: Scope, name: str, *, actor: str) -> bool:
        key, now = (scope.user_id, scope.workspace_id), _now()
        with self._database.transaction(write=True) as connection:
            if connection.execute(_SQL_DELETE_TARGET, (*key, name)).rowcount != 1:
                return False
            self._audit(connection, scope, ASSISTANT_TARGET_REMOVED, actor, now, target=name)
        return True

    # ================================================================ hand-offs
    def record_handoff(
        self,
        scope: Scope,
        session_id: str,
        *,
        agent: str,
        task_id: str,
        objective: str,
        actor: str,
    ) -> Handoff:
        """That a task in the queue was handed off from this session."""
        return self._handoff(
            scope,
            session_id,
            kind="agent",
            target=agent,
            task_id=task_id,
            objective=objective,
            acknowledgement="",
            actor=actor,
            type_=ASSISTANT_HANDOFF,
        )

    def record_dispatch(
        self,
        scope: Scope,
        session_id: str,
        *,
        kind: str,
        objective: str,
        acknowledgement: str,
        actor: str,
    ) -> Handoff:
        """What a simulated external agent records: the request, the kind
        that was chosen, and when. Nothing ran (section 19.3)."""
        if kind not in EXTERNAL_KINDS:
            raise StorageError(f"{kind} is not an external kind of agent")
        return self._handoff(
            scope,
            session_id,
            kind="external",
            target=kind,
            task_id="",
            objective=objective,
            acknowledgement=acknowledgement,
            actor=actor,
            type_=ASSISTANT_DISPATCH_SIMULATED,
        )

    def _handoff(
        self,
        scope: Scope,
        session_id: str,
        *,
        kind: TargetKind,
        target: str,
        task_id: str,
        objective: str,
        acknowledgement: str,
        actor: str,
        type_: str,
    ) -> Handoff:
        now, handoff_id = _now(), _new_id("hnd")
        try:
            made = Handoff(
                id=handoff_id,
                session_id=session_id,
                kind=kind,
                target=target,
                task_id=task_id,
                objective=objective,
                acknowledgement=acknowledgement,
                created_at=now,
                created_by=actor,
            )
        except ValidationError as exc:
            raise StorageError("this hand-off can't be stored: a field is out of bounds") from exc
        with self._database.transaction(write=True) as connection:
            connection.execute(
                _SQL_INSERT_HANDOFF,
                (
                    scope.user_id,
                    scope.workspace_id,
                    handoff_id,
                    session_id,
                    kind,
                    target,
                    task_id,
                    objective,
                    acknowledgement,
                    _stamp(now),
                    actor,
                ),
            )
            self._audit(
                connection,
                scope,
                type_,
                actor,
                now,
                text=objective,
                handoff=handoff_id,
                target=target,
                session=session_id,
                **({"task": task_id} if task_id else {}),
            )
        return made

    def list_handoffs(
        self, scope: Scope, session_id: str, *, limit: int = 200
    ) -> tuple[Handoff, ...]:
        """This session's hand-offs, newest first."""
        with self._database.transaction(write=False) as connection:
            rows = connection.execute(
                _SQL_HANDOFFS, (scope.user_id, scope.workspace_id, session_id, limit)
            ).fetchall()
        return tuple(_handoff(row) for row in rows)

    def mark_reported(self, scope: Scope, handoff_id: str) -> bool:
        """That a hand-off's answer was put in front of the conversation.
        Once: False when it had been."""
        with self._database.transaction(write=True) as connection:
            changed = connection.execute(
                _SQL_REPORT_HANDOFF,
                (_stamp(_now()), scope.user_id, scope.workspace_id, handoff_id),
            )
        return changed.rowcount == 1

    # ================================================================ inventory
    def inventory(self, scope: Scope, session_id: str) -> Inventory:
        facts = self.list_facts(scope)
        summaries = self.list_summaries(scope, session_id)
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=False) as connection:
            (pieces,) = connection.execute(_SQL_COUNT_PIECES, (*key, session_id)).fetchone()
            (vectors,) = connection.execute(_SQL_COUNT_VECTORS, key).fetchone()
            (handoffs,) = connection.execute(_SQL_COUNT_HANDOFFS, (*key, session_id)).fetchone()
        return Inventory(
            pinned=sum(1 for fact in facts if fact.pinned),
            facts=sum(1 for fact in facts if not fact.pinned),
            summaries=len(summaries),
            covers_from=min((item.covers_from for item in summaries), default=None),
            covers_to=max((item.covers_to for item in summaries), default=None),
            pieces=int(pieces),
            vectors=int(vectors),
            handoffs=int(handoffs),
        )


def _fact(row: tuple[object, ...]) -> Fact:
    try:
        return Fact(
            id=str(row[0]),
            text=str(row[1]),
            pinned=bool(row[2]),
            origin="model" if row[3] == "model" else "person",
            created_at=_moment(row[4]),
            updated_at=_moment(row[5]),
        )
    except ValidationError as exc:
        raise StorageError("a stored fact can't be read: it is not as it was written") from exc


def _summary(row: tuple[object, ...]) -> Summary:
    try:
        return Summary(
            id=str(row[0]),
            session_id=str(row[1]),
            first_position=int(str(row[2])),
            last_position=int(str(row[3])),
            covers_from=_moment(row[4]),
            covers_to=_moment(row[5]),
            level=int(str(row[6])),
            text=str(row[7]),
            edited=bool(row[8]),
            created_at=_moment(row[9]),
        )
    except (ValidationError, ValueError) as exc:
        raise StorageError("a stored summary can't be read: it is not as it was written") from exc


def _piece(row: tuple[object, ...]) -> Piece:
    try:
        return Piece(
            id=str(row[0]),
            session_id=str(row[1]),
            position=int(str(row[2])),
            said_at=_moment(row[3]),
            text=str(row[4]),
            role="person" if row[5] == "person" else "assistant" if row[5] == "assistant" else "",
        )
    except (ValidationError, ValueError) as exc:
        raise StorageError("a recalled piece can't be read: it is not as it was written") from exc


def _target(row: tuple[object, ...]) -> Target:
    try:
        return Target(
            name=str(row[0]),
            kind="external" if row[1] == "external" else "agent",
            added_at=_moment(row[2]),
            added_by=str(row[3]),
        )
    except ValidationError as exc:
        raise StorageError("a stored allow-list entry can't be read") from exc


def _handoff(row: tuple[object, ...]) -> Handoff:
    try:
        return Handoff(
            id=str(row[0]),
            session_id=str(row[1]),
            kind="external" if row[2] == "external" else "agent",
            target=str(row[3]),
            task_id=str(row[4]),
            objective=str(row[5]),
            acknowledgement=str(row[6]),
            created_at=_moment(row[7]),
            created_by=str(row[8]),
            reported_at=None if row[9] is None else _moment(row[9]),
        )
    except ValidationError as exc:
        raise StorageError("a stored hand-off can't be read") from exc


def _encode_vector(vector: Sequence[float]) -> bytes:
    """A vector as little-endian float32 bytes. Not pickle: just the numbers."""
    if not 0 < len(vector) <= MAX_VECTOR_DIMENSIONS:
        raise ValueError(f"an embedding must have 1 to {MAX_VECTOR_DIMENSIONS} dimensions")
    try:
        values = array("f", vector)
    except (TypeError, OverflowError) as exc:
        raise ValueError("an embedding must be a sequence of numbers") from exc
    if not all(math.isfinite(value) for value in values):
        raise ValueError("an embedding must not contain NaN or infinity")
    if sys.byteorder == "big":  # pragma: no cover - no supported platform is big-endian
        values.byteswap()
    return values.tobytes()


def _decode_vector(blob: object, dimensions: object) -> tuple[float, ...]:
    if (
        not isinstance(blob, bytes)
        or not isinstance(dimensions, int)
        or not 0 < dimensions <= MAX_VECTOR_DIMENSIONS
        or len(blob) != dimensions * _FLOAT_BYTES
    ):
        raise StorageError("a stored embedding does not have the size its row declares")
    values = array("f")
    values.frombytes(blob)
    if sys.byteorder == "big":  # pragma: no cover - no supported platform is big-endian
        values.byteswap()
    if not all(math.isfinite(value) for value in values):
        raise StorageError("a stored embedding contains a value that is not a number")
    return tuple(values)
