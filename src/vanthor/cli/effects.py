"""Tool calls with an unknown outcome, for the command line (ADR-0031).

What :mod:`vanthor.memory.effects` records, the worker and ``vanthor
agents`` use in three ways, and this module is where the store meets them:

* the worker hands a run the log it records its calls in, bound to the task
  the worker holds (:class:`ClaimedEffects`);
* a run of a task whose earlier run left such a call is told so, as data,
  and is refused the tools no person has looked at (:func:`told`,
  :func:`note`);
* a person is shown the calls (:func:`lines`) before deciding to put the
  task back in the queue.

Every sentence here is the harness's own. What goes into one from a stored
row is a tool's name (checked when the row was written), a run's number, a
time and one of the harness's codes: never text a model wrote.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC
from pathlib import Path

from vanthor.core.errors import StorageError
from vanthor.memory.agents import Claim
from vanthor.memory.effects import EffectStart, TaskEffect, TaskEffects
from vanthor.memory.sqlite_agents import has_agent_tables
from vanthor.memory.sqlite_effects import SQLiteTaskEffects
from vanthor.memory.store import Scope

# What a row that was never closed is said to have ended with.
NEVER_ENDED = "the run ended while it was under way"


def open_effects(path: Path) -> SQLiteTaskEffects:
    """The one place the CLI chooses the store of recorded tool calls."""
    return SQLiteTaskEffects(path)


def read_effects(path: Path, scope: Scope, task_id: str) -> tuple[TaskEffect, ...]:
    """The recorded calls of a task, for a command that only looks. Changes
    nothing: a database that is not there, or from before these rows, has
    none."""
    if not has_agent_tables(path):
        return ()
    return SQLiteTaskEffects(path, read_only=True).list_effects(scope, task_id)


class ClaimedEffects:
    """The :class:`~vanthor.memory.effects.EffectLog` of one claimed task's
    run: every write names the claim, so a worker that lost the task
    records no call, and its runtime then makes none."""

    def __init__(self, store: TaskEffects, scope: Scope, claim: Claim) -> None:
        self._store = store
        self._scope = scope
        self._claim = claim

    def begin(self, start: EffectStart) -> int:
        claim = self._claim
        return self._store.begin(self._scope, claim.task.id, claim.run, claim.lease_token, start)

    def end(self, number: int, *, answered: bool, code: str = "") -> None:
        claim = self._claim
        closed = self._store.end(
            self._scope,
            claim.task.id,
            claim.run,
            claim.lease_token,
            number,
            answered=answered,
            code=code,
        )
        if not closed:
            raise StorageError(
                f"task {claim.task.id} is not this worker's any more: the record of the "
                "call was not closed"
            )


def claimed(store: SQLiteTaskEffects, scope: Scope, claim: Claim) -> ClaimedEffects | None:
    """The log a worker hands the run of a task it holds. None for a
    database that has no table for it (see ``SQLiteTaskEffects.recording``):
    the run then records nothing, as the version that wrote this database
    did, and keeps the rule inside the run."""
    return ClaimedEffects(store, scope, claim) if store.recording() else None


def unknown(effects: Sequence[TaskEffect]) -> tuple[TaskEffect, ...]:
    """The calls whose outcome is not known, of tools that are not safe to
    repeat: what a later run is told of, looked at by a person or not."""
    return tuple(effect for effect in effects if effect.unknown and not effect.repeat_safe)


def _how(effect: TaskEffect) -> str:
    return effect.code or NEVER_ENDED


def _when(effect: TaskEffect) -> str:
    return f"{effect.started_at.astimezone(UTC):%Y-%m-%d %H:%M:%S} UTC"


def told(effects: Sequence[TaskEffect]) -> dict[str, str]:
    """For the runtime (``unknown_outcomes``): the tools a new run of the
    task is not to call on a model's word, each with the sentence about its
    call. Only calls no person has looked at: a person who put the task
    back in the queue with ``--effects-reviewed`` decided that it may."""
    sentences: dict[str, str] = {}
    for effect in effects:
        if effect.unresolved:
            sentences[effect.tool] = (
                f"a call of {effect.tool} in run {effect.run} of this task ended without an "
                f"answer ({_how(effect)}), so what it changed is not known"
            )
    return sentences


def note(effects: Sequence[TaskEffect]) -> str:
    """What is added to the objective of a run whose task has such calls
    behind it, or nothing. The run is told what is known, as a fact from
    the harness, so that it can look before it does something twice."""
    calls = unknown(effects)
    if not calls:
        return ""
    listed = "\n".join(
        f"- {effect.tool} (run {effect.run}, {_when(effect)}): {_how(effect)}" for effect in calls
    )
    looked = (
        "A person has looked at this and put the task back in the queue."
        if not any(effect.unresolved for effect in calls)
        else "No person has looked at every one of them: a tool whose call was not looked "
        "at is not run again in this run."
    )
    return (
        "\n\n[A note from VANTHOR about earlier runs of this task. It is not part of the "
        "task.]\n"
        "These tool calls of an earlier run ended without an answer, so what they changed "
        f"is not known:\n{listed}\n{looked}\n"
        "If a tool that only reads can show what already happened, use it before doing any "
        "of it again, and say in your answer what could not be confirmed."
    )


def lines(effects: Sequence[TaskEffect]) -> list[str]:
    """For a person: the calls whose outcome is not known, one per line,
    and whether someone has looked. Empty when there are none. A call of a
    tool that is safe to repeat is listed too, and said to be that."""
    shown: list[str] = []
    for effect in effects:
        if not effect.unknown:
            continue
        state = (
            "safe to repeat"
            if effect.repeat_safe
            else "not looked at"
            if effect.reviewed_at is None
            else f"looked at by {effect.reviewed_by} on "
            f"{effect.reviewed_at.astimezone(UTC):%Y-%m-%d %H:%M:%S} UTC"
        )
        origin = f" (plugin {effect.plugin})" if effect.plugin else ""
        shown.append(
            f"run {effect.run}, {_when(effect)}: {effect.tool}{origin} ended without an "
            f"answer ({_how(effect)}). {state[:1].upper()}{state[1:]}"
        )
    return shown
