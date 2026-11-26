"""Retention: what a prune is asked and what it answers (ADR-0020, slice 4).

Until slice 4 nothing a person stored about an agent's work was ever
removed: a task kept its objective and its answer, and each run its events.
A *prune* removes what is old. This module says what one is and has no SQL
in it. The SQLite adapter is :mod:`vanthor.memory.sqlite_retention`.

What every adapter must hold to:

* **Only a task that is over.** ``completed``, ``failed`` or ``cancelled``,
  and ended before the moment the request names. A queued or running task,
  its runs and its events are never removed, whatever the request says.
* **Never the audit log, never the usage ledger.** What a pruned task was
  allowed to do stays on record, and what it cost still counts.
* **The record is part of the removal.** A prune that removes something
  appends one ``retention.pruned`` audit record in the same transaction:
  counts and cut-off moments, never an objective or an answer. No record,
  no removal.
* **A chain that is still going keeps its tasks**, and so does the newest
  task of each schedule and trigger (:class:`PruneResult` counts them).
* **A key stays taken.** The dedupe key of a pruned task is kept, so that
  "one task per key, ever" is still true (:meth:`TaskQueue.enqueue_once
  <vanthor.memory.agents.TaskQueue.enqueue_once>` refuses it).

* **A removal is many short writes, and never more than was shown.** One
  call of :meth:`Retention.prune` is one batch and one transaction. It
  counts nothing it does not have to: what is kept back is counted once,
  by the look and by the first batch, not by every batch. The first batch
  is handed what the person was shown and refuses to start if more would
  go now. Every batch is told how many tasks are still covered by what was
  shown, and removes no more than that.

The request carries moments, not ages. Whoever asks works out "ninety days
ago" once and hands the same moment to the look and to the removal, so what
a person was shown and what is removed are chosen by one reading of a clock.
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, Self, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator

from vanthor.memory.store import IDENTIFIER_PATTERN, Scope

# How many tasks one write of a prune removes at most (or, for a prune of
# events alone, how many tasks' events). A prune holds the database's write
# lock while it works, and a worker's heartbeat needs that lock: a large
# prune is several short writes, each with its own record. Whoever calls
# has to let go of the database between two of them (``cli/prune.py``
# pauses): SQLite's lock is not handed out in turn, and a writer that waits
# does not get in between two writes that follow each other at once.
MAX_PRUNE_BATCH = 500
# A cursor that is past every task: that part of the prune is over.
CURSOR_END = 2**62
DEFAULT_PRUNE_BATCH = MAX_PRUNE_BATCH
# The youngest thing a prune may be asked to remove. Not a safety rule (the
# statuses are): it keeps a typo from removing this morning's answers.
MIN_PRUNE_AGE_SECONDS = 3600.0


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class PruneRequest(_Frozen):
    """What to remove. At least one of the two moments."""

    # Finished tasks that ended before this moment go, with their runs and
    # their stored events.
    tasks_before: datetime | None = None
    # The stored events of finished tasks that ended before this moment go.
    # The tasks, their answers and their runs stay.
    events_before: datetime | None = None
    # Only this agent's, or everyone's in the scope.
    agent_id: str | None = Field(default=None, pattern=IDENTIFIER_PATTERN)

    @model_validator(mode="after")
    def _asks_for_something(self) -> Self:
        if self.tasks_before is None and self.events_before is None:
            raise ValueError("a prune needs a moment before which tasks or events are removed")
        for moment in (self.tasks_before, self.events_before):
            if moment is not None and moment.tzinfo is None:
                raise ValueError("a prune's moment needs a time zone")
        return self


class PruneResult(_Frozen):
    """What a prune removed, or what a look says it would remove."""

    # Tasks, and how many of each status, as ``(status, count)``.
    tasks: int = Field(default=0, ge=0)
    by_status: tuple[tuple[str, int], ...] = ()
    runs: int = Field(default=0, ge=0)
    # Every stored event that goes: those of the tasks that go, and those
    # removed for their age alone.
    events: int = Field(default=0, ge=0)
    # Tasks that are old enough and stay: part of a trigger chain that still
    # has a task queued or running, or the newest task of a schedule or a
    # trigger.
    kept_chain: int = Field(default=0, ge=0)
    kept_latest: int = Field(default=0, ge=0)
    # Of the tasks that go, those with a dedupe key. The key stays taken.
    keys: int = Field(default=0, ge=0)
    # Tasks that could not be removed: the database refused something about
    # that one task. The others were removed.
    skipped: int = Field(default=0, ge=0)
    # A removal works in batches. True: there may be more to remove, and
    # ``cursor`` is where the next batch goes on.
    more: bool = False
    cursor: int = Field(default=0, ge=0)
    # The same for the events that go for their age alone, which are
    # removed first, a batch of tasks' events at a time.
    events_cursor: int = Field(default=0, ge=0)
    # True: a task could be removed now that is not covered by what was
    # shown (a chain ended, or a schedule moved on, since the look). It was
    # left. Whoever asked has to look again.
    beyond: bool = False

    @property
    def empty(self) -> bool:
        return not (self.tasks or self.runs or self.events)

    def plus(self, other: PruneResult) -> PruneResult:
        """Two batches of one prune, added up."""
        statuses = dict(self.by_status)
        for status, count in other.by_status:
            statuses[status] = statuses.get(status, 0) + count
        return PruneResult(
            tasks=self.tasks + other.tasks,
            by_status=tuple(sorted(statuses.items())),
            runs=self.runs + other.runs,
            events=self.events + other.events,
            kept_chain=max(self.kept_chain, other.kept_chain),
            kept_latest=max(self.kept_latest, other.kept_latest),
            keys=self.keys + other.keys,
            skipped=self.skipped + other.skipped,
            more=other.more,
            cursor=other.cursor,
            events_cursor=other.events_cursor,
            beyond=other.beyond,
        )


@runtime_checkable
class Retention(Protocol):
    """Removing what is old, isolated by scope.

    Both methods raise :class:`~vanthor.core.errors.StorageError` when the
    storage fails.
    """

    def preview(self, scope: Scope, request: PruneRequest) -> PruneResult:
        """What :meth:`prune` would remove now. Changes nothing."""
        ...

    def prune(
        self,
        scope: Scope,
        request: PruneRequest,
        *,
        actor: str,
        confirmation: str,
        limit: int = DEFAULT_PRUNE_BATCH,
        cursor: int = 0,
        events_cursor: int = 0,
        shown: PruneResult | None = None,
        most_tasks: int | None = None,
    ) -> PruneResult:
        """Remove one batch, and append its audit record in the same write.

        A batch is one kind of work. While there are events that go for
        their age alone (``request.events_before``), it removes those of at
        most ``limit`` tasks, from ``events_cursor`` on. After that, at most
        ``limit`` tasks, taken in the order they were queued from ``cursor``
        on. The caller goes on with ``result.cursor`` and
        ``result.events_cursor`` while ``result.more``, and lets other
        writers in between two calls. A task the database refuses to remove
        is left, counted in ``skipped``, and does not keep the others from
        going.

        ``shown``: what :meth:`preview` said, for the first batch. With it,
        the batch counts again under the write lock, once, and raises
        :class:`~vanthor.core.errors.StorageError` without removing anything
        if more tasks, runs or events would go now than were shown. Its
        result carries the kept-back counts. Without it nothing is counted.

        ``most_tasks``: how many tasks may still be removed (what was shown,
        less what earlier batches removed). The batch removes no more. If a
        task could go beyond that, it stays and ``result.beyond`` is true.
        """
        ...
