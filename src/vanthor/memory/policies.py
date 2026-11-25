"""The workspace policy storage interface (ADR-0018).

A workspace's permission policy is stored as one JSON document per scope.
This layer keeps the document and does not interpret it: what a tool rule or
a plugin grant means is :mod:`vanthor.security.workspace`'s business, and
``memory`` must not import ``security``. The CLI carries the document from
one to the other.

Two rules hold for every adapter:

* **A change and its audit record are one write.** :meth:`PolicyStore.put_policy`
  takes the audit entry that explains the change and stores both or neither.
  There is no stored policy without a record of who made it so.
* **No lost updates.** A writer says which revision it read. If the stored
  policy has another one by then, the write is refused.
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from vanthor.memory.audit import AuditEntry, AuditRecord
from vanthor.memory.store import NO_REVISION, Scope

MAX_POLICY_CHARS = 256_000


class StoredPolicy(BaseModel):
    """One scope's policy document, as stored."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scope: Scope
    # JSON text. Validated into a WorkspacePolicy by the caller.
    document: str = Field(min_length=2, max_length=MAX_POLICY_CHARS)
    # A random token, replaced on every change.
    revision: str = Field(min_length=1)
    updated_at: datetime


@runtime_checkable
class PolicyStore(Protocol):
    """Workspace policies, isolated by scope."""

    def get_policy(self, scope: Scope) -> StoredPolicy | None:
        """The scope's stored policy, or None if it never had one."""
        ...

    def put_policy(
        self,
        scope: Scope,
        document: str,
        *,
        expected_revision: str = NO_REVISION,
        audit: AuditEntry,
    ) -> tuple[StoredPolicy, AuditRecord]:
        """Store ``document`` as the scope's policy and append ``audit``, together.

        ``expected_revision`` is the revision the caller read, or
        ``NO_REVISION`` when the scope had no stored policy. If it is not the
        current one, :class:`~vanthor.core.errors.PolicyConflict` is raised
        and nothing is written.
        """
        ...
