"""Tool calls that may have changed something, and what became of them
(ADR-0031; Phase 1, B10 part B).

A tool's timeout tells the harness that it stopped waiting. It does not say
that nothing happened: the handler may have finished its work a moment
later, or half of it. The same is true of a run that was stopped while a
tool ran, of a plugin host that crashed, and of a worker process that died.
In each case a call of a tool that changes something **ended without an
answer**, and what it changed is not known.

This module is the record that makes that a fact the harness can act on:

* Before the handler of a tool that changes something starts, a row is
  written (:meth:`EffectLog.begin`). When the handler has answered, the row
  is closed (:meth:`EffectLog.end`). The same order as a file write's
  intent (ADR-0029): first the record, then the effect.
* A row that was closed as ``unknown``, and a row that was never closed, is
  a call whose outcome is not known. A process that dies mid-call leaves
  exactly that behind, without having to do anything.

What is concluded from the rows is decided by code, in three places: the
runtime does not run such a tool again on a model's word, the queue does
not start another attempt of the task by itself, and ``vanthor agents
retry`` asks a person first. No model is asked whether a repeat is safe.

**What a row holds.** Which tool, from which plugin, in which run of which
task, when, and how it ended. Not the arguments and not the result: those
are content, and the stored event log (:mod:`vanthor.memory.runlog`) is
where content goes, cleaned of secrets. A row here is a fact about a call,
like a row of ``agent_runs`` is a fact about a run.

**It is not the audit record.** The audit log already says that the call
was allowed. These rows can be removed with their task (retention), and
nothing may be concluded from them about what was *permitted*.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from vanthor.core.errors import StorageError
from vanthor.memory.store import Scope

# The code of a tool call that was not run again, and of a task that is not
# tried again by itself, because an earlier call ended without an answer.
EFFECT_UNKNOWN = "effect_unknown"
# The code of a tool call that was not run because its start could not be
# recorded. Not recorded means not run, as with the audit log.
EFFECT_UNRECORDED = "effect_unrecorded"

# How a tool call can end without having answered, by the code the registry
# gives the outcome. ``tool_timeout``: the harness stopped waiting.
# ``tool_crashed``: the handler (or a plugin's host process) failed in a
# way it did not choose. Every other error is the tool's own answer (it
# raised ``ToolExecutionError`` and said what it did or refused).
NO_ANSWER_CODES: frozenset[str] = frozenset({"tool_timeout", "tool_crashed"})

# ``open``: begun and not closed. Read as unknown by everything but the run
# that is still inside the call.
EffectOutcome = Literal["open", "answered", "unknown"]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class EffectStart(_Frozen):
    """What is written down before a tool that changes something starts."""

    execution_id: str = Field(max_length=64)
    # As the audit record holds it: the ID if it has the shape of one,
    # otherwise a marker and its hash. Never free text of a model.
    tool_call_id: str = Field(max_length=128)
    tool: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    plugin: str = Field(default="", max_length=40)
    # ``Tool.repeat_safe``, as it was when the call started.
    repeat_safe: bool = False


class TaskEffect(_Frozen):
    """One recorded call, as it is read back."""

    task_id: str
    run: int = Field(ge=1)
    # The number of the call among the recorded calls of its run, from 1.
    seq: int = Field(ge=1)
    execution_id: str
    tool_call_id: str
    tool: str
    plugin: str = ""
    repeat_safe: bool = False
    started_at: datetime
    ended_at: datetime | None = None
    outcome: EffectOutcome = "open"
    # For ``unknown``: the code the call ended with (NO_ANSWER_CODES). Empty
    # for a row that was never closed.
    code: str = ""
    # Set when a person said they had looked (``vanthor agents retry
    # --effects-reviewed``), with the actor that said so.
    reviewed_at: datetime | None = None
    reviewed_by: str = ""

    @property
    def unknown(self) -> bool:
        """Whether what this call changed is not known."""
        return self.outcome != "answered"

    @property
    def unresolved(self) -> bool:
        """Unknown, of a tool that is not safe to repeat, and no person has
        looked: what the rules of ADR-0031 act on."""
        return self.unknown and not self.repeat_safe and self.reviewed_at is None


class EffectsUnreviewed(StorageError):
    """A task was to be put back in the queue while a tool call of it has
    an outcome nobody knows and no person has said they looked."""

    code = EFFECT_UNKNOWN


@runtime_checkable
class EffectLog(Protocol):
    """What a runtime is given to record the calls of one run (the worker
    binds it to the task it holds). Both methods may block: the runtime
    calls them off the event loop."""

    def begin(self, start: EffectStart) -> int:
        """Record that the call is about to start, and return its number.
        Raises :class:`~vanthor.core.errors.StorageError` when that could
        not be written, or the task is not this worker's any more: the
        call is then not made."""
        ...

    def end(self, number: int, *, answered: bool, code: str = "") -> None:
        """Close the record of call ``number``: the tool answered, or it
        ended without an answer, with ``code``. Raises ``StorageError``
        when that could not be written. The row then stays open, which
        reads as unknown: the cautious direction."""
        ...


@runtime_checkable
class TaskEffects(Protocol):
    """The stored effects of background tasks, isolated by scope. Every
    method raises ``StorageError`` when the storage fails."""

    def begin(
        self, scope: Scope, task_id: str, run: int, lease_token: str, start: EffectStart
    ) -> int:
        """Write the row of a call that is about to start and return its
        number in the run. Raises ``StorageError``, and writes nothing,
        when the task is not running ``run`` under ``lease_token``."""
        ...

    def end(
        self,
        scope: Scope,
        task_id: str,
        run: int,
        lease_token: str,
        seq: int,
        *,
        answered: bool,
        code: str = "",
    ) -> bool:
        """Close the row. False, and nothing is written, when the task is
        not running that run under ``lease_token`` any more or the row is
        not open."""
        ...

    def list_effects(self, scope: Scope, task_id: str) -> tuple[TaskEffect, ...]:
        """Every recorded call of the task, in the order they were made."""
        ...
