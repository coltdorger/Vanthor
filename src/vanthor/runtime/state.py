"""Explicit execution state machine (VAN-017, ADR-0006).

Every execution is in exactly one :class:`ExecutionState`, and it can only move
along the edges in :data:`TRANSITIONS`. An illegal move raises
:class:`~vanthor.core.errors.InvalidStateTransition`, so bugs surface loudly
instead of silently corrupting an execution. Terminal states have no outgoing
edges.

::

    CREATED -> QUEUED -> RUNNING <-> AWAITING_TOOL <-> AWAITING_APPROVAL
                            |              |                  |
                            v              v                  v
          COMPLETED | FAILED | CANCELLED | TIMED_OUT | BUDGET_EXHAUSTED
"""

from __future__ import annotations

from enum import StrEnum

from vanthor.core.errors import InvalidStateTransition


class ExecutionState(StrEnum):
    CREATED = "created"
    QUEUED = "queued"
    RUNNING = "running"
    AWAITING_TOOL = "awaiting_tool"
    AWAITING_APPROVAL = "awaiting_approval"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"
    BUDGET_EXHAUSTED = "budget_exhausted"

    @property
    def is_terminal(self) -> bool:
        return not TRANSITIONS[self]


_S = ExecutionState
_ENDINGS = frozenset({_S.FAILED, _S.CANCELLED, _S.TIMED_OUT, _S.BUDGET_EXHAUSTED})

TRANSITIONS: dict[ExecutionState, frozenset[ExecutionState]] = {
    _S.CREATED: frozenset({_S.QUEUED, _S.RUNNING, _S.CANCELLED}),
    _S.QUEUED: frozenset({_S.RUNNING, _S.CANCELLED}),
    _S.RUNNING: frozenset({_S.AWAITING_TOOL, _S.COMPLETED}) | _ENDINGS,
    _S.AWAITING_TOOL: frozenset({_S.RUNNING, _S.AWAITING_APPROVAL}) | _ENDINGS,
    _S.AWAITING_APPROVAL: frozenset({_S.AWAITING_TOOL}) | _ENDINGS,
    _S.COMPLETED: frozenset(),
    _S.FAILED: frozenset(),
    _S.CANCELLED: frozenset(),
    _S.TIMED_OUT: frozenset(),
    _S.BUDGET_EXHAUSTED: frozenset(),
}


def check_transition(current: ExecutionState, target: ExecutionState) -> None:
    if target not in TRANSITIONS[current]:
        raise InvalidStateTransition(f"illegal transition {current.value} -> {target.value}")
