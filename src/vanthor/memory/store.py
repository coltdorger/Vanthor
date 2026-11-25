"""The session storage interface (ADR-0016).

This module says *what* a session store does and has no SQL in it. The
runtime and the CLI depend on :class:`SessionStore`. An adapter (today
:mod:`vanthor.memory.sqlite`) implements it, and a PostgreSQL adapter can be
added later without either caller changing.

Two rules hold for every adapter:

* **Every call is scoped.** A :class:`Scope` (user and workspace) is the first
  argument of every method, and an adapter must never return, change or
  delete a record outside it. A record in another scope is "not found".
* **Stored content is untrusted.** What comes back was written by a model, a
  tool or a user at some earlier time, and possibly edited on disk since. An
  adapter validates it into :class:`~vanthor.core.messages.Message` objects
  and never returns a ``system`` message.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from vanthor.core.messages import Message

# One shape for user, workspace and session identifiers: short, printable and
# free of anything a path, a shell or a terminal treats specially.
IDENTIFIER_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
MAX_TITLE_CHARS = 80


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Scope(_Frozen):
    """Whose data a call may touch. Comes from configuration, never from a model."""

    user_id: str = Field(pattern=IDENTIFIER_PATTERN)
    workspace_id: str = Field(pattern=IDENTIFIER_PATTERN)

    def __str__(self) -> str:
        return f"user={self.user_id}, workspace={self.workspace_id}"


class SessionRecord(_Frozen):
    """One stored conversation, without its messages."""

    id: str = Field(pattern=IDENTIFIER_PATTERN)
    scope: Scope
    title: str
    created_at: datetime
    updated_at: datetime
    message_count: int = Field(ge=0)


class StoredMessage(_Frozen):
    """One message of a session, with where and when it was stored."""

    position: int = Field(ge=0)
    # The run that added it. All messages of one run form one turn.
    execution_id: str
    created_at: datetime
    message: Message


def title_from(text: str) -> str:
    """A one-line session title made from an objective."""
    return " ".join(text.split())[:MAX_TITLE_CHARS]


@runtime_checkable
class SessionStore(Protocol):
    """Durable conversations, isolated by scope.

    Every method raises :class:`~vanthor.core.errors.StorageError` when the
    storage itself fails. "Not found" is not an error: it is ``None``,
    ``False``, ``0`` or an empty tuple.
    """

    def get_session(self, scope: Scope, session_id: str) -> SessionRecord | None:
        """The session, or None if this scope has no session with that ID."""
        ...

    def list_sessions(self, scope: Scope, *, limit: int = 50) -> tuple[SessionRecord, ...]:
        """This scope's sessions, most recently used first."""
        ...

    def load_messages(self, scope: Scope, session_id: str) -> tuple[StoredMessage, ...]:
        """The session's messages in order. Empty if the session doesn't exist."""
        ...

    def append_messages(
        self,
        scope: Scope,
        session_id: str,
        *,
        execution_id: str,
        messages: Sequence[Message],
        expected_count: int,
        title: str,
    ) -> SessionRecord:
        """Add one turn to the end of a session, creating the session if needed.

        All of ``messages`` are stored or none are. ``expected_count`` is how
        many messages the caller believes the session has (0 for a new one).
        If it has a different number, somebody else wrote to it in the
        meantime and :class:`~vanthor.core.errors.SessionConflict` is raised.
        ``title`` is used only when the session is created.
        """
        ...

    def rename_session(self, scope: Scope, session_id: str, title: str) -> bool:
        """Change the title. False if the session doesn't exist."""
        ...

    def rewind_session(self, scope: Scope, session_id: str, *, turns: int = 1) -> int:
        """Remove the last ``turns`` turns. Returns how many messages were removed."""
        ...

    def delete_session(self, scope: Scope, session_id: str) -> bool:
        """Remove the session and its messages. False if it doesn't exist."""
        ...
