"""Triggers: a task that is queued because another task ended (ADR-0020, slice 3).

A *trigger* is a stored rule: "when a task of agent A ends as completed (or
failed, or either), queue this objective for agent B". Nothing listens for
it. The queue applies the rule in the transaction that ends the task
(:meth:`vanthor.memory.agents.TaskQueue.finish`), so the follow-up task and
the ending it follows are one write, and from there the follow-up is a task
like any other: claimed under a lease, run under its own agent's tools and
limits, the workspace policy, the budget and the stop file.

**A trigger is small on purpose.** Every part of it is something a person
typed and confirmed:

* *which agent's tasks* set it off, and *which ending*;
* *which agent* the follow-up is for;
* *the objective* of the follow-up, as a fixed text.

Nothing in it is chosen while it runs. In particular **nothing of the task
that ended reaches the follow-up**: not its objective, not its answer, not
its error. A model's output therefore can't pick the next agent, can't pick
its tools, and can't write a word of what the next model is asked. The
follow-up's row names the trigger and the task it follows, for a person to
read (``vanthor agents task``), and the next model is not shown either.

**What bounds a chain of triggers.** A trigger's follow-up can set off
another trigger, so three things are counted, all by the queue under its
write lock:

* **Depth.** Every task carries how many follow-ups deep it is. A trigger
  does not fire past :data:`~vanthor.memory.agents.MAX_CHAIN_DEPTH`, so a
  loop (A sets off B, B sets off A) ends.
* **Size.** Every follow-up carries the task its chain began with, and one
  chain gets at most :data:`~vanthor.memory.agents.MAX_CHAIN_TASKS`
  follow-ups, whatever its shape. That is the bound on a chain that fans
  out instead of looping.
* **Once.** A trigger queues at most one task for one source task, ever. A
  unique index holds that even against a bug here. A failed task that a
  person retries and that fails again does not set the same trigger off a
  second time.

And one bound a person meets when storing: at most
:data:`~vanthor.memory.agents.MAX_TRIGGERS_PER_SOURCE` enabled triggers on
one agent, and never one from an agent to itself (that would be an automatic
retry under another name, and ``max_attempts`` is how a retry is allowed).

A trigger that is due and queues nothing leaves an audit record that says
why (``trigger.skipped``), and is counted on the trigger.

This module says what a trigger is and has no SQL. The store is
:mod:`vanthor.memory.sqlite_triggers`. The firing is in
:mod:`vanthor.memory.sqlite_agents`, next to the ending it is part of.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Protocol, Self, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator

from vanthor.memory.agents import MAX_ATTEMPTS, MAX_OBJECTIVE_CHARS
from vanthor.memory.store import IDENTIFIER_PATTERN, Scope

TriggerStatus = Literal["enabled", "disabled"]
# Which ending of a source task sets the trigger off. ``any``: completed or
# failed. A task a person cancelled never does: that is a person's decision
# about one task, not an outcome of work.
TriggerOn = Literal["completed", "failed", "any"]
TRIGGER_ON: tuple[TriggerOn, ...] = ("completed", "failed", "any")


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class TriggerRecord(_Frozen):
    """One stored trigger. Like an agent and a schedule it is never removed:
    the tasks it queued name it. ``disable`` is the off switch."""

    id: str = Field(pattern=IDENTIFIER_PATTERN)
    scope: Scope
    # The agent whose tasks set it off, and how one has to end.
    source_agent_id: str = Field(pattern=IDENTIFIER_PATTERN)
    on: TriggerOn
    # The agent the follow-up is for, and what it is asked. A fixed text.
    target_agent_id: str = Field(pattern=IDENTIFIER_PATTERN)
    objective: str = Field(min_length=1, max_length=MAX_OBJECTIVE_CHARS)
    status: TriggerStatus
    # Attempts of each task it queues. None: the target agent's.
    max_attempts: int | None = Field(default=None, ge=1, le=MAX_ATTEMPTS)
    # Tasks queued, and endings it was due for and queued nothing.
    fired: int = Field(default=0, ge=0)
    skipped: int = Field(default=0, ge=0)
    last_fired_at: datetime | None = None
    last_task_id: str = ""
    revision: str
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def _not_to_itself(self) -> Self:
        if self.source_agent_id == self.target_agent_id:
            raise ValueError("a trigger can't queue a task for the agent that sets it off")
        if not self.objective.strip():
            raise ValueError("a trigger needs an objective")
        return self

    def matches(self, status: str) -> bool:
        """Whether a task that ended as ``status`` sets this trigger off."""
        return status in {"completed", "failed"} and self.on in {status, "any"}


class InvalidTrigger(_Frozen):
    """A stored row that is not a trigger this code can use. It never fires.
    It can still be shown, so that a person finds it, and switched off by
    its ID. Every text in here is as stored, cut to a length that can be
    printed: treat it as untrusted."""

    id: str
    source_agent_id: str
    on: str
    target_agent_id: str
    status: str
    objective: str


@runtime_checkable
class TriggerStore(Protocol):
    """Stored triggers, isolated by scope. Created and changed only by a
    person's commands, and every change is written with its audit record in
    one transaction. Firing is not here: the queue does it when a task ends.

    Every method raises :class:`~vanthor.core.errors.StorageError` when the
    storage fails or the change can't be made.
    """

    def get_trigger(self, scope: Scope, trigger_id: str) -> TriggerRecord | None: ...

    def list_stored(
        self, scope: Scope, *, agent_id: str | None = None
    ) -> tuple[TriggerRecord | InvalidTrigger, ...]:
        """Every stored row, also the ones that are not valid. ``agent_id``
        keeps the triggers that agent sets off or that queue for it."""
        ...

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
        """Store a new trigger, enabled. It applies to tasks that end from
        now on, never to one that has ended already."""
        ...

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
        """Change a trigger, if it is still the one the caller looked at.
        Its two agents can't be changed: that is another trigger."""
        ...

    def disable_trigger(
        self, scope: Scope, trigger_id: str, *, actor: str, digest_key: bytes | None = None
    ) -> bool:
        """Switch a trigger off by its ID alone, also one whose row is not
        valid. False if it was off already. Only ever takes away."""
        ...
