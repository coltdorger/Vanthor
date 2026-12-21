"""The workspace budget through the real runtime: reserve, cap, settle (ADR-0018, slice 2)."""

from __future__ import annotations

import asyncio
import threading
from decimal import Decimal
from pathlib import Path

import pytest

from tests.conftest import Harness
from vanthor.core.errors import ProviderError, StorageError
from vanthor.core.messages import Message, ToolCall, Usage
from vanthor.gateway.accounting import ModelPrice, PriceTable
from vanthor.gateway.mock import ScriptedMockProvider, final, tool_use
from vanthor.gateway.provider import ModelRequest, ModelResponse
from vanthor.memory import Scope
from vanthor.memory.audit import BUDGET_CHANGED, AuditEntry
from vanthor.memory.sqlite_usage import SQLiteUsageStore
from vanthor.memory.usage import Reservation, RunRecord, RunUsage
from vanthor.observability.events import EventType as E
from vanthor.observability.events import render
from vanthor.runtime.execution import CancellationToken, ExecutionLimits
from vanthor.runtime.state import ExecutionState as S

SCOPE = Scope(user_id="local", workspace_id="personal")
D = Decimal
CALL = ToolCall(id="c1", name="calculator", arguments={"operation": "add", "a": 1, "b": 2})
# The model the runs here ask for. Its price is looked up before each call
# (B10): a run under a limit whose model has no price makes no call.
MODEL = "mock-scripted-1"
# One dollar per token, in and out: a scripted response of 10 in and 5 out
# tokens costs exactly 15, and one of 10 and 10 costs 20.
#
# Since B10 a call is only made when the most it can cost fits what the run
# may still spend. At these prices that is some thousands (every byte of the
# request, 2,048 on top, and the whole output limit: see ``bounds``), so the
# budgets here are in the hundred thousands where they used to be in the
# hundreds. What the scripted calls cost is as before.
PRICES = PriceTable(
    prices=(
        ModelPrice(
            model=MODEL,
            input_per_million=D(1_000_000),
            output_per_million=D(1_000_000),
        ),
    )
)


@pytest.fixture
def ledger(tmp_path: Path) -> SQLiteUsageStore:
    return SQLiteUsageStore(tmp_path / "data" / "vanthor.db")


def budget(ledger: SQLiteUsageStore, period: str, amount: str, currency: str = "USD") -> None:
    ledger.set_budget(
        SCOPE,
        period,  # type: ignore[arg-type]
        D(amount),
        currency,
        expected={b.period: b for b in ledger.budgets(SCOPE)}.get(period),  # type: ignore[call-overload]
        audit=AuditEntry(type=BUDGET_CHANGED, actor="os:test"),
    )


def harness(provider, ledger, *, max_cost: str | None = None, prices=PRICES, **kw) -> Harness:
    limits = ExecutionLimits(max_cost=None if max_cost is None else D(max_cost))
    kw.setdefault("model", MODEL)
    return Harness(provider, limits=limits, prices=prices, spending=ledger, **kw)


def bounds(script, objective: str = "Calculate 25 multiplied by 17") -> list[D]:
    """The most each model call of a run of ``script`` can cost at ``PRICES``,
    from the requests a run with no limit sent: a token for every byte of
    the request, 2,048 for what a host adds, and the whole output limit."""
    provider = ScriptedMockProvider(list(script))
    assert Harness(provider, model=MODEL, prices=PRICES).run(objective).succeeded
    return [
        D(len(request.model_dump_json().encode("utf-8")) + 2048 + request.max_output_tokens)
        for request in provider.requests
    ]


def day(ledger: SQLiteUsageStore) -> tuple[D, D, D]:
    (status,) = (p for p in ledger.status(SCOPE).periods if p.period == "day")
    return status.spent, status.reserved, status.available


def rendered(h: Harness, type_: E) -> str:
    return "\n".join(render(event) or "" for event in h.sink.events if event.type is type_)


def events(h: Harness, type_: E) -> list[dict]:
    return [event.data for event in h.sink.events if event.type is type_]


def test_a_run_reserves_then_settles_what_it_cost(ledger):
    budget(ledger, "day", "100000")
    h = harness(ScriptedMockProvider([tool_use(CALL), final("3")]), ledger)
    execution = h.run()
    assert execution.state is S.COMPLETED
    # What was left of the day became the run's cost limit.
    assert execution.budget_cap == D(100000) and execution.limits.max_cost == D(100000)
    assert events(h, E.BUDGET_RESERVED) == [{"cap": "100000", "currency": "USD"}]
    assert events(h, E.BUDGET_SETTLED) == [{"charged": "35", "currency": "USD", "cost_known": True}]
    assert day(ledger) == (D(35), D(0), D(99965))
    # The ledger write comes after the run's own last event, and is rendered.
    assert h.sink.types()[-2:] == [E.EXECUTION_COMPLETED, E.BUDGET_SETTLED]
    assert "[BUDGET] Reserved 100000 USD" in rendered(h, E.BUDGET_RESERVED)
    assert render(h.sink.events[-1]) == "[BUDGET] Recorded: 35 USD counted"
    (row,) = ledger.report(SCOPE, by="model", since_day="2000-01-01")
    assert (row.provider, row.model, row.calls, row.input_tokens, row.output_tokens) == (
        "mock",
        "mock-scripted-1",
        2,
        20,
        15,
    )


def test_the_runs_own_max_cost_is_capped_by_what_the_budget_has_left(ledger):
    first, second = bounds([tool_use(CALL), final("3")])
    # Room for the first call, and after it not for the second.
    room = first + 10
    assert D(20) + second > room
    budget(ledger, "day", str(room))
    provider = ScriptedMockProvider([tool_use(CALL), final("3")])
    h = harness(provider, ledger, max_cost="500000")
    execution = h.run()
    # The first call fits what the day has, and cost 20. The second could
    # cost more than what is left after it, and is not made. (Before B10 it
    # was made, and the day ended 5 below zero.)
    assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "max_cost")
    assert "what the workspace's budget had left" in (execution.error_message or "")
    assert execution.limits.max_cost == room and len(provider.requests) == 1
    assert day(ledger) == (D(20), D(0), room - 20)
    # And the next run finds less than one call can cost: no model call is
    # made for it, and it ends as a run the budget did not admit.
    provider = ScriptedMockProvider([final("never")])
    refused = harness(provider, ledger)
    execution = refused.run()
    assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "workspace_budget")
    assert provider.requests == [] and execution.model_calls == 0
    assert events(refused, E.LIMIT_REACHED)[0]["limit"] == "workspace_budget"
    # Something was left, so it held a reservation. It gave it back whole.
    assert events(refused, E.BUDGET_SETTLED) == [
        {"charged": "0", "currency": "USD", "cost_known": True}
    ]
    assert day(ledger) == (D(20), D(0), room - 20)


def test_a_smaller_max_cost_than_the_budget_is_what_is_reserved(ledger):
    budget(ledger, "day", "100000")
    seen: list[tuple[D, D, D]] = []

    class Looking(ScriptedMockProvider):
        async def complete(self, request: ModelRequest) -> ModelResponse:
            seen.append(day(ledger))
            return await super().complete(request)

    execution = harness(Looking([final("ok")]), ledger, max_cost="40000").run()
    assert execution.succeeded and seen == [(D(0), D(40000), D(60000))]


def test_two_runs_at_once_share_the_budget_and_neither_can_take_it_all(ledger):
    """Two runs start together. Each asks for enough for both of its calls,
    and the budget has that once, and room for one more call. Together they
    are admitted for no more than the budget, and the one that came second
    is held to what was left."""
    one_call, next_call = bounds([tool_use(CALL), final("3")], "a")
    asked = D(20) + next_call
    budget(ledger, "day", str(asked + one_call))
    both_started = threading.Barrier(2)

    class Meeting(ScriptedMockProvider):
        async def complete(self, request: ModelRequest) -> ModelResponse:
            if len(self.requests) == 0:
                await asyncio.to_thread(both_started.wait, 10)
            return await super().complete(request)

    def one() -> Harness:
        return harness(Meeting([tool_use(CALL), final("3")]), ledger, max_cost=str(asked))

    first, second = one(), one()

    async def together():
        return await asyncio.gather(first.runtime.run("a"), second.runtime.run("b"))

    executions = asyncio.run(together())
    caps = sorted(execution.budget_cap for execution in executions)
    assert caps == [one_call, asked]
    by_cap = {execution.budget_cap: execution for execution in executions}
    # The run with enough finished (35). The other made the one call it had
    # room for (20) and was stopped before its second.
    assert by_cap[asked].state is S.COMPLETED
    held = by_cap[one_call]
    assert (held.state, held.error_code, held.model_calls) == (S.BUDGET_EXHAUSTED, "max_cost", 1)
    spent, reserved, left = day(ledger)
    assert (spent, reserved) == (D(55), D(0))
    # Not over at all. (Before B10: over by the one call of the second run
    # that crossed its own line.)
    assert left >= 0


# The model these runs ask for has a price, so their calls are made. The
# scripted mock answers under its own name, which has none here: an answer
# whose cost can't be computed, which is what the two tests below are about.
# (Before B10 they got there with a model that had no price at all. Such a
# run now makes no call: ``test_a_model_with_no_price_makes_no_call``.)
ASKED = "asked-for-1"
ASKED_ONLY = PriceTable(
    prices=(
        ModelPrice(model=ASKED, input_per_million=D(1_000_000), output_per_million=D(1_000_000)),
    )
)


def test_unknown_cost_fails_closed_under_a_budget_and_counts_in_full(ledger):
    budget(ledger, "day", "100000")
    h = harness(
        ScriptedMockProvider([tool_use(CALL), final("3")]),
        ledger,
        max_cost="30000",
        prices=ASKED_ONLY,
        model=ASKED,
    )
    execution = h.run()
    # No max_cost problem of its own would have stopped a run without a
    # budget either way: here the budget's reservation is the limit, and a
    # cost that can't be computed is not "within" it.
    assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "cost_unknown")
    assert execution.model_calls == 1 and execution.tool_calls == 0
    assert events(h, E.BUDGET_SETTLED) == [
        {"charged": "30000", "currency": "USD", "cost_known": False}
    ]
    assert "its cost is unknown" in (render(h.sink.events[-1]) or "")
    assert day(ledger) == (D(30000), D(0), D(70000))
    (estimate,) = ledger.status(SCOPE).estimates
    assert (estimate.cost, estimate.charged) == (None, D(30000))


def test_unknown_cost_fails_closed_even_when_the_run_has_no_max_cost(ledger):
    budget(ledger, "day", "100000")
    h = harness(
        ScriptedMockProvider([tool_use(CALL), final("3")]), ledger, prices=ASKED_ONLY, model=ASKED
    )
    execution = h.run()
    assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "cost_unknown")
    assert execution.model_calls == 1
    assert day(ledger) == (D(100000), D(0), D(0))


@pytest.mark.parametrize("max_cost", [None, "30000"])
def test_a_model_with_no_price_makes_no_call(ledger, max_cost):
    """What a call to it would cost can't be bounded, so under a budget it
    is not made, and nothing is charged. (Before B10 it was made once, and
    the whole reservation was charged for it.)"""
    budget(ledger, "day", "100000")
    provider = ScriptedMockProvider([tool_use(CALL), final("3")])
    h = harness(provider, ledger, max_cost=max_cost, prices=PriceTable())
    execution = h.run()
    assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "cost_unknown")
    assert provider.requests == [] and execution.model_calls == 0
    assert events(h, E.BUDGET_SETTLED) == [{"charged": "0", "currency": "USD", "cost_known": True}]
    assert day(ledger) == (D(0), D(0), D(100000))
    assert ledger.status(SCOPE).estimates == ()


def test_a_budget_in_another_currency_starts_nothing(ledger):
    budget(ledger, "day", "100", currency="EUR")
    provider = ScriptedMockProvider([final("never")])
    execution = harness(provider, ledger).run()
    assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "workspace_budget")
    assert provider.requests == []


def test_without_a_budget_the_ledger_records_and_limits_nothing(ledger):
    h = harness(ScriptedMockProvider([final("ok")]), ledger)
    execution = h.run()
    assert execution.succeeded and execution.budget_cap is None
    assert execution.limits.max_cost is None
    assert events(h, E.BUDGET_RESERVED) == [{"cap": None, "currency": "USD"}]
    assert "the workspace has no budget" in rendered(h, E.BUDGET_RESERVED)
    (row,) = ledger.report(SCOPE, by="day", since_day="2000-01-01")
    assert (row.runs, row.known_cost, row.unknown) == (1, D(15), 0)


def test_usage_is_recorded_for_the_workspace_the_run_ran_in(ledger):
    budget(ledger, "day", "100")
    other = Scope(user_id="local", workspace_id="beta")
    h = harness(ScriptedMockProvider([final("ok")]), ledger)
    execution = h.run(workspace_id="beta")
    # beta has no budget: alpha's does not apply there, and beta's run is beta's.
    assert execution.succeeded and execution.budget_cap is None
    assert day(ledger) == (D(0), D(0), D(100))
    assert len(ledger.report(other, by="day", since_day="2000-01-01")) == 1


# ---------------------------------------------------------------- every ending settles
@pytest.mark.parametrize(
    ("script", "limits", "state"),
    [
        ([ProviderError("down")], {}, S.FAILED),
        ([tool_use(CALL)] * 3, {"max_iterations": 2}, S.BUDGET_EXHAUSTED),
        ([final("")], {}, S.FAILED),
    ],
)
def test_a_run_that_does_not_complete_still_settles(ledger, script, limits, state):
    budget(ledger, "day", "100000")
    calls = [
        tool_use(ToolCall(id=f"c{n}", name="calculator", arguments=CALL.arguments))
        if not isinstance(item, ProviderError) and item.message.tool_calls
        else item
        for n, item in enumerate(script)
    ]
    h = Harness(
        ScriptedMockProvider(calls),
        model=MODEL,
        limits=ExecutionLimits(max_provider_retries=0, **limits),
        prices=PRICES,
        spending=ledger,
    )
    execution = h.run()
    assert execution.state is state
    # Each of the three ended for its own reason, and not for the budget.
    assert execution.error_code in {"provider_error", "max_iterations", "invalid_model_response"}
    assert len(events(h, E.BUDGET_SETTLED)) == 1
    assert ledger.status(SCOPE).open_runs == ()
    (row,) = ledger.report(SCOPE, by="day", since_day="2000-01-01")
    assert row.runs == 1


def test_a_cancelled_and_a_timed_out_run_settle(ledger):
    budget(ledger, "day", "100000")

    class Slow:
        """Never answers, and says when its call has begun."""

        name = "mock"

        def __init__(self) -> None:
            self.started = threading.Event()

        async def complete(self, request: ModelRequest) -> ModelResponse:
            self.started.set()
            await asyncio.sleep(30)
            raise AssertionError("unreachable")

    # The test is about a call that was in flight, so each run must reach its
    # call first. A 50 ms timeout, or a cancel after 50 ms, sometimes ended a
    # run on the Windows runner before it had called the model, and then the
    # cost was rightly known (nothing was sent).
    slow = Slow()
    timed_out = Harness(
        slow,
        model=MODEL,
        limits=ExecutionLimits(timeout_seconds=0.5, max_cost=D(7000)),
        prices=PRICES,
        spending=ledger,
    )
    assert timed_out.run().state is S.TIMED_OUT
    assert slow.started.is_set(), "the run timed out before its model call"

    waiting = Slow()
    cancelled = harness(waiting, ledger, max_cost="9000")

    async def scenario() -> None:
        task = asyncio.create_task(cancelled.runtime.run("x"))
        for _ in range(500):
            if waiting.started.is_set():
                break
            await asyncio.sleep(0.01)
        assert waiting.started.is_set(), "the run never reached its model call"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    for h in (timed_out, cancelled):
        # A call that was in flight may have cost something nobody saw: the
        # cost is unknown, and the most the call can have cost is counted.
        # That is inside the reservation, or the call would not have been
        # made. (Before B10 these runs had limits of 7 and 9, far below one
        # call, asked for a model with no price, and were charged the limit.)
        assert [e["cost_known"] for e in events(h, E.BUDGET_SETTLED)] == [False]
    assert ledger.status(SCOPE).open_runs == ()
    estimates = sorted((r.state, r.charged) for r in ledger.status(SCOPE).estimates)
    (most_x,) = bounds([final("x")], "x")
    (most,) = bounds([final("x")])
    assert estimates == [("cancelled", most_x), ("timed_out", most)]
    assert most_x <= D(9000) and most <= D(7000)


def test_a_run_cancelled_before_it_starts_reserves_nothing(ledger):
    budget(ledger, "day", "1000")
    token = CancellationToken()
    token.cancel("no")
    h = harness(ScriptedMockProvider([final("never")]), ledger)
    assert h.run(cancel=token).state is S.CANCELLED
    assert not events(h, E.BUDGET_RESERVED) and day(ledger)[0:2] == (D(0), D(0))


# ---------------------------------------------------------------- a ledger that fails
class Broken:
    def __init__(self, *, on: str, inner: SQLiteUsageStore, error: Exception) -> None:
        self._on, self._inner, self._error = on, inner, error

    def reserve(self, scope: Scope, **kw) -> Reservation:
        if self._on == "reserve":
            raise self._error
        return self._inner.reserve(scope, **kw)

    def settle(self, scope: Scope, execution_id: str, usage: RunUsage) -> RunRecord:
        if self._on == "settle":
            raise self._error
        return self._inner.settle(scope, execution_id, usage)


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (StorageError("the usage database failed: locked"), "storage_error"),
        (RuntimeError("boom"), "internal_error"),
    ],
)
def test_a_ledger_that_cannot_admit_means_no_run(ledger, error, code):
    provider = ScriptedMockProvider([final("never")])
    h = harness(provider, Broken(on="reserve", inner=ledger, error=error))
    execution = h.run()
    assert (execution.state, execution.error_code) == (S.FAILED, code)
    assert provider.requests == [] and not execution.spending_reserved


@pytest.mark.parametrize(
    "error", [StorageError("the usage database failed: locked"), RuntimeError("x")]
)
def test_a_settlement_that_fails_leaves_the_reservation_counting(ledger, error):
    budget(ledger, "day", "100000")
    h = harness(
        ScriptedMockProvider([final("ok")]),
        Broken(on="settle", inner=ledger, error=error),
        max_cost="40000",
    )
    execution = h.run()
    # The answer was produced and is returned. What can't be done is the
    # bookkeeping, and that fails in the cautious direction.
    assert execution.state is S.COMPLETED
    (failed,) = events(h, E.BUDGET_FAILED)
    assert failed["error"] in {"the usage database failed: locked", "RuntimeError"}
    assert "keeps counting" in (render(h.sink.events[-1]) or "")
    assert day(ledger) == (D(0), D(40000), D(60000))


def test_the_ledger_write_does_not_block_the_event_loop(ledger):
    budget(ledger, "day", "100000")
    ticked = threading.Event()
    threads: set[str] = set()

    class Waiting(Broken):
        def reserve(self, scope: Scope, **kw) -> Reservation:
            threads.add(threading.current_thread().name)
            assert ticked.wait(timeout=5), "the event loop was blocked during the reservation"
            ticked.clear()
            return self._inner.reserve(scope, **kw)

        def settle(self, scope: Scope, execution_id: str, usage: RunUsage) -> RunRecord:
            threads.add(threading.current_thread().name)
            assert ticked.wait(timeout=5), "the event loop was blocked during the settlement"
            return self._inner.settle(scope, execution_id, usage)

    h = harness(
        ScriptedMockProvider([final("ok")]), Waiting(on="", inner=ledger, error=RuntimeError())
    )

    async def scenario():
        async def ticker() -> None:
            while True:
                ticked.set()
                await asyncio.sleep(0.005)

        background = asyncio.create_task(ticker())
        try:
            return await h.runtime.run("x")
        finally:
            background.cancel()

    assert asyncio.run(scenario()).succeeded
    assert threads and threading.main_thread().name not in threads


def test_a_reservation_made_while_the_run_is_cancelled_is_still_settled(ledger):
    budget(ledger, "day", "100")
    entered, release = threading.Event(), threading.Event()

    class SlowReserve(Broken):
        def reserve(self, scope: Scope, **kw) -> Reservation:
            entered.set()
            release.wait(timeout=5)
            return self._inner.reserve(scope, **kw)

    h = harness(
        ScriptedMockProvider([final("never")]),
        SlowReserve(on="", inner=ledger, error=RuntimeError()),
    )

    async def scenario() -> None:
        task = asyncio.create_task(h.runtime.run("x"))
        await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0.02)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    # The write could not be recalled, so the run found out that it holds a
    # reservation, and gave it back: nothing was spent.
    assert len(events(h, E.BUDGET_SETTLED)) == 1
    assert ledger.status(SCOPE).open_runs == () and day(ledger)[1] == D(0)


def test_a_message_only_response_is_not_needed_for_the_usage_line():
    # Guard for the helper above: the scripted responses carry the usage the
    # price arithmetic in this file assumes.
    assert final("x").usage == Usage(input_tokens=10, output_tokens=5)
    assert tool_use(CALL).usage == Usage(input_tokens=10, output_tokens=10)
    assert Message.assistant(text="x").text == "x"


# ====================== a failed call that may have been billed (ADR-0024, 47)
def lost(message: str = "timed out after it was sent") -> ProviderError:
    """A retryable failure of a call that went out: the host may have
    generated, and billed, an answer nobody received."""
    return ProviderError(message, retryable=True, unmetered=True)


@pytest.mark.parametrize("stream", [False, True])
def test_under_a_cost_limit_a_call_that_may_have_been_billed_is_not_retried(ledger, stream):
    provider = ScriptedMockProvider([lost(), final("a second billed call")])
    h = harness(provider, ledger, max_cost="30000", stream=stream, model="mock-scripted-1")
    execution = h.run()
    assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "cost_unknown")
    # The point: one request went out, not two.
    assert len(provider.requests) == 1
    assert events(h, E.MODEL_RETRY) == []
    message = execution.error_message or ""
    assert "was not retried" in message and "timed out after it was sent" in message
    # The model has a price: what is unknown is what the lost call used.
    assert "mock/mock-scripted-1 (usage_missing)" in message
    assert [e["limit"] for e in events(h, E.LIMIT_REACHED)] == ["max_cost"]


def test_a_budget_alone_is_a_limit_that_refuses_the_blind_retry(ledger):
    """No max_cost of the run's own: what the budget's reservation left the
    run is its limit, and it is protected the same way."""
    budget(ledger, "day", "100000")
    budget(ledger, "run", "40000")
    provider = ScriptedMockProvider([lost(), final("a second billed call")])
    h = harness(provider, ledger, model="mock-scripted-1")
    execution = h.run()
    assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "cost_unknown")
    assert len(provider.requests) == 1
    (settled,) = events(h, E.BUDGET_SETTLED)
    assert settled["cost_known"] is False


def test_it_is_also_refused_after_calls_that_were_paid_for(ledger):
    provider = ScriptedMockProvider([tool_use(CALL), lost(), final("3")])
    h = harness(provider, ledger, max_cost="100000", model="mock-scripted-1")
    execution = h.run()
    assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "cost_unknown")
    assert len(provider.requests) == 2 and execution.tool_calls == 1


def test_without_a_limit_the_same_failure_is_retried_as_before(ledger):
    provider = ScriptedMockProvider([lost(), final("recovered")])
    h = Harness(provider, prices=PRICES)
    execution = h.run()
    assert (execution.state, execution.result) == (S.COMPLETED, "recovered")
    assert len(provider.requests) == 2 and len(events(h, E.MODEL_RETRY)) == 1
    # The cost is unknown, and with no limit that is a report, not a stop.
    assert execution.cost.total is None


def test_a_failure_that_cant_have_cost_anything_is_retried_under_a_limit(ledger):
    """A refused connection, an error status: nothing was generated. The
    cost is still known, so the limit can still be evaluated."""
    refused = ProviderError("HTTP 503", retryable=True)
    provider = ScriptedMockProvider([refused, final("recovered")])
    h = harness(provider, ledger, max_cost="30000")
    execution = h.run()
    assert (execution.state, execution.result) == (S.COMPLETED, "recovered")
    assert len(provider.requests) == 2 and execution.cost.total == D(15)


def test_a_lost_call_to_a_model_priced_at_zero_is_retried_under_a_limit(ledger):
    """Free by declaration (a server a person runs): an unmetered call to
    it costs 0, the cost stays known, and the retry goes ahead."""
    free = PriceTable(
        prices=(ModelPrice(model="mock-scripted-1", input_per_million=0, output_per_million=0),)
    )
    provider = ScriptedMockProvider([lost(), final("recovered")])
    h = harness(provider, ledger, max_cost="30", prices=free, model="mock-scripted-1")
    execution = h.run()
    assert (execution.state, execution.result) == (S.COMPLETED, "recovered")
    assert len(provider.requests) == 2


def test_a_chain_does_not_fall_back_past_a_lost_paid_call_under_a_limit(ledger):
    """With a router the retry would go to the next route: a second host,
    a second bill, under a limit that had already stopped counting."""
    from vanthor.gateway.routing import Route, RoutingProvider

    first = ScriptedMockProvider([lost("no first event")])
    second = ScriptedMockProvider([final("from the backup")])
    router = RoutingProvider(
        [
            Route(name="main", provider=first, model="mock-scripted-1"),
            Route(name="backup", provider=second, model="mock-scripted-1"),
        ],
        chain="work",
    )
    h = harness(router, ledger, max_cost="30000", model="mock-scripted-1")
    execution = h.run()
    assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "cost_unknown")
    assert len(first.requests) == 1 and second.requests == []
