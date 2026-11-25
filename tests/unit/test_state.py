import pytest

from vanthor.core.errors import InvalidStateTransition
from vanthor.runtime.execution import Execution, ExecutionLimits
from vanthor.runtime.state import TRANSITIONS, ExecutionState, check_transition

S = ExecutionState
TERMINAL = {S.COMPLETED, S.FAILED, S.CANCELLED, S.TIMED_OUT, S.BUDGET_EXHAUSTED}


def test_every_state_has_a_transition_entry():
    assert set(TRANSITIONS) == set(ExecutionState)


@pytest.mark.parametrize("state", sorted(TERMINAL))
def test_terminal_states_have_no_exits(state):
    assert state.is_terminal
    for target in ExecutionState:
        with pytest.raises(InvalidStateTransition):
            check_transition(state, target)


@pytest.mark.parametrize(
    ("src", "dst"),
    [
        (S.CREATED, S.COMPLETED),  # must run first
        (S.RUNNING, S.AWAITING_APPROVAL),  # approval only happens during tool handling
        (S.AWAITING_APPROVAL, S.RUNNING),
        (S.AWAITING_APPROVAL, S.COMPLETED),
        (S.QUEUED, S.AWAITING_TOOL),
    ],
)
def test_illegal_transitions(src, dst):
    with pytest.raises(InvalidStateTransition):
        check_transition(src, dst)


def test_every_non_terminal_state_can_be_cancelled():
    for state in set(ExecutionState) - TERMINAL:
        check_transition(state, S.CANCELLED)


def test_execution_records_finish_time():
    ex = Execution(
        objective="o",
        agent_id="a",
        session_id="s",
        user_id="u",
        workspace_id="w",
        model="m",
        provider="p",
        available_tools=frozenset(),
        limits=ExecutionLimits(),
    )
    assert ex.transition(S.RUNNING) is S.CREATED
    assert ex.finished_at is None
    ex.transition(S.COMPLETED)
    assert ex.finished_at is not None and ex.succeeded
