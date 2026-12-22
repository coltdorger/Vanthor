"""A cost limit is asked about before a model call, not after it (B10, part A).

Until this change a run's ``max_cost`` was compared with what the run had
cost after each model call. The call that crossed the limit was made and paid
for, and the day's budget went below zero by its price. Now the runtime asks
before every call what the call can cost at most, and does not make a call
that could take the run past its limit.

Prices here are one dollar per token, so a cost is a count of tokens. The
most one call can cost is computed in this file from the request the provider
was sent, by the definition in ADR-0018 and not by calling the runtime's own
function: every byte of the request counts as a token, 2,048 tokens are added
for what a host adds, and the whole output limit counts as used.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from pathlib import Path

import pytest

from tests.conftest import Harness
from vanthor.core.errors import ProviderError
from vanthor.core.messages import Message, ToolCall, Usage
from vanthor.gateway.accounting import ModelPrice, PriceTable
from vanthor.gateway.mock import ScriptedMockProvider, final, tool_use
from vanthor.gateway.provider import ModelRequest, ModelResponse, StopReason
from vanthor.memory import Scope
from vanthor.memory.audit import BUDGET_CHANGED, AuditEntry
from vanthor.memory.sqlite_usage import SQLiteUsageStore
from vanthor.memory.usage import AgentAllowance, AssignmentAllowance, Reservation
from vanthor.observability.events import EventType as E
from vanthor.runtime.execution import ExecutionLimits
from vanthor.runtime.state import ExecutionState as S

SCOPE = Scope(user_id="local", workspace_id="personal")
D = Decimal
CALL = ToolCall(id="c1", name="calculator", arguments={"operation": "add", "a": 1, "b": 2})
# The model a run asks for is the one whose price is looked up before the
# call. Every real adapter answers under the name it was asked for. The
# scripted mock answers as this one whatever it is asked, so it is asked.
MODEL = "mock-scripted-1"
PRICES = PriceTable(
    prices=(
        ModelPrice(
            model=MODEL,
            input_per_million=D(1_000_000),
            output_per_million=D(1_000_000),
        ),
    )
)
HOST_ALLOWANCE = 2048
# What the two scripted answers cost at these prices: 10 in and 10 out, then
# 10 in and 5 out.
FIRST_COST, SECOND_COST = D(20), D(15)


def two_calls() -> list[ModelResponse]:
    return [tool_use(CALL), final("3")]


def bounds(script: Callable[[], list[ModelResponse]] = two_calls) -> list[Decimal]:
    """The most each call of ``script`` can cost, from the requests a run
    with no limit sent."""
    provider = ScriptedMockProvider(script())
    assert harness(provider).run().succeeded
    return [
        D(len(request.model_dump_json().encode("utf-8")) + HOST_ALLOWANCE)
        + D(request.max_output_tokens)
        for request in provider.requests
    ]


@pytest.fixture
def ledger(tmp_path: Path) -> SQLiteUsageStore:
    return SQLiteUsageStore(tmp_path / "data" / "vanthor.db")


def budget(ledger: SQLiteUsageStore, period: str, amount: Decimal) -> None:
    ledger.set_budget(
        SCOPE,
        period,  # type: ignore[arg-type]
        amount,
        "USD",
        expected={b.period: b for b in ledger.budgets(SCOPE)}.get(period),  # type: ignore[call-overload]
        audit=AuditEntry(type=BUDGET_CHANGED, actor="os:test"),
    )


def day(ledger: SQLiteUsageStore) -> tuple[Decimal, Decimal, Decimal]:
    (status,) = (p for p in ledger.status(SCOPE).periods if p.period == "day")
    return status.spent, status.reserved, status.available


def harness(
    provider, max_cost: Decimal | None = None, *, spending=None, prices=PRICES, **limits
) -> Harness:
    return Harness(
        provider,
        model=MODEL,
        limits=ExecutionLimits(max_cost=max_cost, **limits),
        prices=prices,
        spending=spending,
    )


def events(h: Harness, type_: E) -> list[dict]:
    return [event.data for event in h.sink.events if event.type is type_]


# ---------------------------------------------------------------- the run's own limit
def test_a_call_that_could_pass_the_limit_is_not_made():
    """The case of the review: a limit of 5, and a first call that costs 15.
    It used to be made, and the run ended 10 over its limit."""
    provider = ScriptedMockProvider([final("never")])
    h = harness(provider, D(5))
    execution = h.run()
    assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "max_cost")
    assert provider.requests == []
    assert execution.cost.total == 0 and execution.model_calls == 0
    # No model was asked, so no turn of the loop took place.
    assert execution.iterations == 0
    assert not events(h, E.MODEL_INVOKED)
    (limit,) = events(h, E.LIMIT_REACHED)
    assert limit["limit"] == "max_cost"
    # The person is told the three numbers the decision was made from.
    message = execution.error_message or ""
    (first,) = bounds(lambda: [final("x")])
    assert f"can cost up to {first} USD" in message
    assert "0 USD is spent" in message and "limit of 5 USD" in message
    assert "was not made" in message


def test_a_run_stops_before_the_call_that_does_not_fit_and_after_the_one_that_did():
    _first, second = bounds()
    # One short of what the second call needs on top of what the first cost.
    provider = ScriptedMockProvider(two_calls())
    h = harness(provider, FIRST_COST + second - 1)
    execution = h.run()
    assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "max_cost")
    assert len(provider.requests) == 1 and execution.model_calls == 1
    assert execution.cost.total == FIRST_COST
    # The tool the first answer asked for ran. The second model call did not
    # happen, and is not counted as a turn.
    assert execution.tool_calls == 1 and execution.iterations == 1
    assert "20 USD is spent" in (execution.error_message or "")
    # With exactly enough, the run is not held back.
    provider = ScriptedMockProvider(two_calls())
    execution = harness(provider, FIRST_COST + second).run()
    assert execution.state is S.COMPLETED
    assert execution.cost.total == FIRST_COST + SECOND_COST


@pytest.mark.parametrize("step", range(8))
def test_a_run_never_costs_more_than_its_limit(step: int):
    first, second = bounds()
    limit = [
        D(0),
        D(1),
        first - 1,
        first,
        first + FIRST_COST,
        FIRST_COST + second - 1,
        FIRST_COST + second,
        10 * second,
    ][step]
    provider = ScriptedMockProvider(two_calls())
    execution = harness(provider, limit).run()
    assert execution.cost.total is not None and execution.cost.total <= limit
    made = len(provider.requests)
    assert made == (0 if limit < first else 1 if limit < FIRST_COST + second else 2)
    assert (execution.state is S.COMPLETED) == (made == 2)


def test_a_model_with_no_price_is_not_called_under_a_limit():
    """It used to be called once, and the run stopped when the answer's cost
    could not be computed. What a call costs is as unknown before it."""
    unpriced = PriceTable(
        prices=(ModelPrice(model="other", input_per_million=1, output_per_million=1),)
    )
    provider = ScriptedMockProvider([final("never")])
    h = harness(provider, D(1_000_000), prices=unpriced)
    execution = h.run()
    assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "cost_unknown")
    assert provider.requests == [] and execution.iterations == 0
    assert "mock/mock-scripted-1" in (execution.error_message or "")
    assert "was not made" in (execution.error_message or "")
    assert events(h, E.LIMIT_REACHED)[0]["limit"] == "max_cost"


def test_a_model_priced_at_zero_is_not_held_back_by_any_limit():
    free = PriceTable(prices=(ModelPrice(model=MODEL, input_per_million=0, output_per_million=0),))
    for limit in (D(0), D("0.01")):
        execution = harness(ScriptedMockProvider(two_calls()), limit, prices=free).run()
        assert execution.state is S.COMPLETED and execution.cost.total == 0


def test_a_run_with_no_limit_is_not_asked_anything():
    for prices in (PRICES, PriceTable()):
        provider = ScriptedMockProvider(two_calls())
        h = harness(provider, None, prices=prices)
        assert h.run().state is S.COMPLETED and len(provider.requests) == 2
        assert not events(h, E.LIMIT_REACHED)


def test_a_retry_is_a_call_and_is_asked_about_like_the_first():
    """A call that failed before anything was sent cost nothing, and its
    retry goes ahead under the same question."""
    (first,) = bounds(lambda: [final("ok")])
    provider = ScriptedMockProvider([ProviderError("refused", retryable=True), final("ok")])
    execution = harness(provider, first, max_provider_retries=1).run()
    assert execution.state is S.COMPLETED and len(provider.requests) == 2
    assert execution.cost.total == SECOND_COST


def test_a_call_that_reports_more_than_its_bound_still_ends_the_run():
    """The bound rests on what a provider is asked for. A provider that
    reports more than that broke the request's own limit, and nothing asked
    beforehand can see it coming: the check after the call is still there."""
    first, _second = bounds()
    greedy = ModelResponse(
        message=Message.assistant(tool_calls=(CALL,)),
        stop_reason=StopReason.TOOL_USE,
        usage=Usage(input_tokens=10, output_tokens=int(first) * 3),
        model="mock-scripted-1",
    )
    provider = ScriptedMockProvider([greedy, final("never")])
    execution = harness(provider, first * 2).run()
    assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "max_cost")
    assert len(provider.requests) == 1 and execution.tool_calls == 0
    assert "exceeded" in (execution.error_message or "")


# ---------------------------------------------------------------- the workspace's budget
def test_the_days_budget_is_not_passed(ledger):
    """The review's numbers: a limit of 5 and a day's budget of 10. The day
    used to end at 15 spent and 5 below zero."""
    budget(ledger, "day", D(10))
    provider = ScriptedMockProvider([final("never")])
    h = harness(provider, D(5), spending=ledger)
    execution = h.run()
    assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "max_cost")
    assert provider.requests == []
    assert events(h, E.BUDGET_SETTLED) == [{"charged": "0", "currency": "USD", "cost_known": True}]
    assert day(ledger) == (D(0), D(0), D(10))


def test_what_a_budget_has_left_is_not_passed_by_the_run_after(ledger):
    """Exhaust a budget before a retry. The first run leaves less than one
    call can cost. The second is admitted, because something is left, and
    used to make the call that took the day below zero."""
    (first,) = bounds(lambda: [final("ok")])
    budget(ledger, "day", first + 10)
    assert harness(ScriptedMockProvider([final("ok")]), spending=ledger).run().succeeded
    left = first + 10 - SECOND_COST
    assert day(ledger) == (SECOND_COST, D(0), left)

    provider = ScriptedMockProvider([final("never")])
    h = harness(provider, spending=ledger)
    execution = h.run()
    # Not the run's limit: it has none. The budget's, and that passes by
    # itself when the day ends, so the code is the one of a run the budget
    # did not admit. A queue hands such a task back.
    assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "workspace_budget")
    assert provider.requests == [] and execution.iterations == 0
    assert execution.budget_cap == left
    message = execution.error_message or ""
    assert f"can cost up to {first} USD" in message
    assert "what the workspace's budget had left" in message
    assert events(h, E.LIMIT_REACHED)[0]["limit"] == "workspace_budget"
    # The reservation is given back whole, and the day is where it was.
    assert events(h, E.BUDGET_SETTLED) == [{"charged": "0", "currency": "USD", "cost_known": True}]
    assert day(ledger) == (SECOND_COST, D(0), left)


def test_a_run_that_worked_and_then_met_the_budget_is_a_run_that_ended(ledger):
    """Only a run that did nothing is "not admitted". One that made a call
    and was then stopped by what the budget had left has ended, and a queue
    counts it as an attempt."""
    first, second = bounds()
    budget(ledger, "day", FIRST_COST + second - 1)
    assert first <= FIRST_COST + second - 1
    provider = ScriptedMockProvider(two_calls())
    execution = harness(provider, spending=ledger).run()
    assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "max_cost")
    assert len(provider.requests) == 1 and execution.iterations == 1
    assert "what the workspace's budget had left" in (execution.error_message or "")
    spent, reserved, available = day(ledger)
    assert (spent, reserved) == (FIRST_COST, D(0)) and available == second - 1


def test_the_runs_own_limit_is_not_called_the_budgets(ledger):
    """A limit of the run's own that can't fit one call fails the same way
    every time. It is not handed back to wait for a day that changes nothing."""
    (first,) = bounds(lambda: [final("ok")])
    budget(ledger, "day", first * 10)
    provider = ScriptedMockProvider([final("never")])
    execution = harness(provider, first - 1, spending=ledger).run()
    assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "max_cost")
    assert provider.requests == []
    assert "what the workspace's budget had left" not in (execution.error_message or "")


def test_a_budget_for_one_run_is_a_limit_and_not_a_remainder(ledger):
    """The workspace's budget "per run" is the same amount for every run: a
    call that does not fit it today does not fit it tomorrow."""
    (first,) = bounds(lambda: [final("ok")])
    budget(ledger, "run", first - 1)
    provider = ScriptedMockProvider([final("never")])
    execution = harness(provider, spending=ledger).run()
    assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "max_cost")
    assert provider.requests == []


def test_what_an_agents_budget_has_left_names_the_agent(ledger):
    """An agent's budget with less left than one call can cost: the run is
    refused in the agent's name, which holds that agent and no other."""
    (first,) = bounds(lambda: [final("ok")])
    bound = ledger.for_agent(AgentAllowance(agent_id="reporter", day=first - 1))
    provider = ScriptedMockProvider([final("never")])
    h = harness(provider, spending=bound)
    execution = h.run()
    assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "agent_budget")
    assert execution.refused_agent == "reporter"
    assert provider.requests == [] and execution.iterations == 0
    assert "agent reporter" in (execution.error_message or "")
    assert events(h, E.LIMIT_REACHED)[0]["limit"] == "agent_budget"


ASSIGNMENT = "fa_0123456789ab"


def test_what_an_assignments_limit_has_left_ends_the_assignments_runs(ledger):
    """An engineering assignment's cost limit counts every run of it. When
    less is left than one call can cost, no run of it can go on, and nothing
    will change that: the code is the one that fails the assignment."""
    (first,) = bounds(lambda: [final("ok")])
    bound = ledger.for_assignment(AssignmentAllowance(assignment_id=ASSIGNMENT, limit=first - 1))
    provider = ScriptedMockProvider([final("never")])
    execution = harness(provider, spending=bound).run()
    assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "forge_cost_limit")
    assert provider.requests == [] and execution.iterations == 0
    assert "the cost limit of the assignment had left" in (execution.error_message or "")


def test_an_assignments_limit_met_after_some_work_fails_the_assignment_too(ledger):
    """What is left of an assignment's limit does not grow back, whether
    the run has asked a model yet or not."""
    first, second = bounds()
    limit = FIRST_COST + second - 1
    assert first <= limit
    bound = ledger.for_assignment(AssignmentAllowance(assignment_id=ASSIGNMENT, limit=limit))
    provider = ScriptedMockProvider(two_calls())
    execution = harness(provider, spending=bound).run()
    assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "forge_cost_limit")
    assert len(provider.requests) == 1 and execution.cost.total == FIRST_COST


def test_what_another_run_of_the_assignment_holds_makes_this_one_wait(ledger):
    """The limit has room, and a run that has not ended holds most of it.
    That passes when the other run settles: this one waits."""
    (first,) = bounds(lambda: [final("ok")])
    bound = ledger.for_assignment(AssignmentAllowance(assignment_id=ASSIGNMENT, limit=first * 2))
    held = bound.reserve(
        SCOPE,
        execution_id="another-run",
        currency="USD",
        max_cost=first + 1,
        timeout_seconds=60,
        spends_nothing=False,
    )
    assert (held.cap, held.lowered_by) == (first + 1, "")
    provider = ScriptedMockProvider([final("never")])
    execution = harness(provider, spending=bound).run()
    assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "forge_cost_held")
    assert provider.requests == [] and execution.budget_cap == first - 1
    assert "another of its runs holds a part of it" in (execution.error_message or "")


# ---------------------------------------------------------------- what the ledger says
def reserve(ledger: SQLiteUsageStore, run: str, max_cost: Decimal | None = None) -> Reservation:
    return ledger.reserve(
        SCOPE,
        execution_id=run,
        currency="USD",
        max_cost=max_cost,
        timeout_seconds=60,
        spends_nothing=False,
    )


def test_a_reservation_says_whose_remainder_its_cap_is(ledger):
    """Read under the lock that admitted the run, from the same numbers."""
    # No budget anywhere: no cap, and nobody's remainder.
    free = reserve(ledger, "r0", D(7))
    assert (free.cap, free.lowered_by, free.agent_id) == (None, "", "")
    budget(ledger, "day", D(100))
    # The run's own limit is the smallest: it is not a remainder.
    own = reserve(ledger, "r1", D(30))
    assert (own.cap, own.lowered_by) == (D(30), "")
    # 70 is left of the day, and it is less than the run asked for.
    day_left = reserve(ledger, "r2", D(500))
    assert (day_left.cap, day_left.lowered_by) == (D(70), "workspace")


def test_a_budget_per_run_is_not_a_remainder_and_a_days_rest_below_it_is(ledger):
    budget(ledger, "run", D(50))
    budget(ledger, "day", D(120))
    first = reserve(ledger, "r1")
    assert (first.cap, first.lowered_by) == (D(50), "")
    second = reserve(ledger, "r2")
    assert (second.cap, second.lowered_by) == (D(50), "")
    # 20 is left of the day: less than the 50 every run may have.
    third = reserve(ledger, "r3")
    assert (third.cap, third.lowered_by) == (D(20), "workspace")


def test_the_last_budget_that_lowered_the_cap_is_named(ledger):
    budget(ledger, "day", D(100))
    reporter = ledger.for_agent(AgentAllowance(agent_id="reporter", day=D(40)))
    # The agent's 40 is under the workspace's 100.
    first = reserve(reporter, "r1")
    assert (first.cap, first.lowered_by, first.agent_id) == (D(40), "agent", "reporter")
    # A second agent the run is counted against, with less than the first.
    rich = AgentAllowance(agent_id="planner", day=D(500))
    both = ledger.for_agent(rich, also=AgentAllowance(agent_id="checker", day=D(5)))
    second = reserve(both, "r2")
    assert (second.cap, second.lowered_by, second.agent_id) == (D(5), "agent", "checker")
    # An assignment's limit, under what the workspace and the agent have.
    stage = ledger.for_agent(rich).for_assignment(
        AssignmentAllowance(assignment_id=ASSIGNMENT, limit=D(3))
    )
    third = reserve(stage, "r3")
    assert (third.cap, third.lowered_by, third.agent_id) == (D(3), "assignment", "")
    # An agent with more than the workspace has left lowers nothing: 52 is
    # what is left of the day.
    fourth = reserve(ledger.for_agent(rich), "r4")
    assert (fourth.cap, fourth.lowered_by, fourth.agent_id) == (D(52), "workspace", "")


def test_two_runs_at_once_can_not_pass_the_budget_together(ledger):
    """Each run holds what it was admitted with until it ends, and neither
    goes past it. So together they stay inside what the day had."""
    first, second = bounds()
    room = FIRST_COST + second
    budget(ledger, "day", room + first)
    seen: list[tuple[Decimal, Decimal, Decimal]] = []

    class Looking(ScriptedMockProvider):
        async def complete(self, request: ModelRequest) -> ModelResponse:
            if not self.requests:
                # While this run holds its share, a second one runs to its end.
                other = harness(ScriptedMockProvider(two_calls()), spending=ledger)
                execution = await other.runtime.run("b")
                seen.append((execution.budget_cap, execution.cost.total, D(execution.model_calls)))
            return await super().complete(request)

    holder = harness(Looking(two_calls()), room, spending=ledger)
    assert holder.run().state is S.COMPLETED
    # The second run got what the first had not reserved: room for its first
    # call and not for its second.
    assert seen == [(first, FIRST_COST, D(1))]
    spent, reserved, available = day(ledger)
    assert (spent, reserved) == (FIRST_COST + SECOND_COST + FIRST_COST, D(0))
    assert available >= 0
