"""Regression tests for the review of v0.4 slice 2 (ADR-0018, section 11):
budgets, retries and the ledger.

Each test here failed before its fix:

* **M2** a budget of 0 admitted paid runs, each of which made one paid call.
* **M3** a stop or a cancel between two provider retries was not seen.
* **M4** one interrupted model call was charged the whole remaining budget.
* **L1** a budget change compared against a value read outside its transaction.
* **L2** a reservation was written from values that can't be read back.
* **L3** a period's sum added amounts in different currencies.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from tests.conftest import Harness
from vanthor.cli import budget as budget_cli
from vanthor.cli.main import EXIT_OK, main
from vanthor.core.errors import BudgetExceeded, ProviderError, StorageError
from vanthor.core.messages import ToolCall
from vanthor.gateway.accounting import ModelPrice, PriceTable
from vanthor.gateway.mock import ScriptedMockProvider, final, tool_use
from vanthor.gateway.provider import ModelRequest, ModelResponse
from vanthor.gateway.routing import Route, RoutingProvider, candidate_models
from vanthor.memory import Scope, SQLiteSecurityStore
from vanthor.memory.audit import BUDGET_CHANGED, AuditEntry
from vanthor.memory.sqlite_usage import SQLiteUsageStore
from vanthor.memory.usage import RunUsage
from vanthor.observability.events import EventType as E
from vanthor.runtime.agent import LOST_CALL_TOKEN_ALLOWANCE
from vanthor.runtime.execution import CancellationToken, ExecutionLimits
from vanthor.runtime.state import ExecutionState as S

SCOPE = Scope(user_id="local", workspace_id="personal")
D = Decimal
MODEL = "mock-scripted-1"
CALL = ToolCall(id="c1", name="calculator", arguments={"operation": "add", "a": 1, "b": 2})


def table(*models: tuple[str, str], currency: str = "USD") -> PriceTable:
    """A price table: (model, price per million tokens, in and out alike)."""
    return PriceTable(
        currency=currency,
        prices=tuple(
            ModelPrice(model=model, input_per_million=D(price), output_per_million=D(price))
            for model, price in models
        ),
    )


# One dollar per token: a scripted answer costs 15 or 20.
PAID = table((MODEL, "1000000"))
FREE = table((MODEL, "0"))
# One dollar per million tokens: a lost call's worst case is a fraction of a cent.
CHEAP = table((MODEL, "1"))


@pytest.fixture
def ledger(tmp_path: Path) -> SQLiteUsageStore:
    return SQLiteUsageStore(tmp_path / "data" / "vanthor.db")


def entry(**data: object) -> AuditEntry:
    return AuditEntry(type=BUDGET_CHANGED, actor="os:test", data=dict(data))


def budget(store: SQLiteUsageStore, period: str, amount: str, currency: str = "USD") -> None:
    store.set_budget(
        SCOPE,
        period,  # type: ignore[arg-type]
        D(amount),
        currency,
        expected={b.period: b for b in store.budgets(SCOPE)}.get(period),  # type: ignore[call-overload]
        audit=entry(),
    )


def day(store: SQLiteUsageStore) -> tuple[D, D, D]:
    (status,) = (p for p in store.status(SCOPE).periods if p.period == "day")
    return status.spent, status.reserved, status.available


def harness(provider, store, *, prices: PriceTable, max_cost: str | None = None, **kw) -> Harness:
    limits = kw.pop("limits", None) or ExecutionLimits(
        max_cost=None if max_cost is None else D(max_cost)
    )
    return Harness(provider, limits=limits, prices=prices, spending=store, model=MODEL, **kw)


def settled(h: Harness) -> list[dict]:
    return [event.data for event in h.sink.events if event.type is E.BUDGET_SETTLED]


# ================================================================ M2: a budget of 0
def test_four_paid_runs_at_once_against_a_budget_of_zero_make_no_model_call(ledger):
    """Before: each was admitted with a cap of 0, made its first call (15) and
    was stopped afterwards. Four runs spent 60 against a budget of nothing."""
    budget(ledger, "day", "0")
    together = threading.Barrier(4)

    class Meeting(ScriptedMockProvider):
        async def complete(self, request: ModelRequest) -> ModelResponse:
            await asyncio.to_thread(together.wait, 5)
            return await super().complete(request)

    providers = [Meeting([final("paid for")]) for _ in range(4)]
    harnesses = [harness(provider, ledger, prices=PAID) for provider in providers]

    async def at_once():
        return await asyncio.gather(*(h.runtime.run("x") for h in harnesses))

    executions = asyncio.run(at_once())
    assert [provider.requests for provider in providers] == [[], [], [], []]
    for execution in executions:
        assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "workspace_budget")
        assert "priced at 0" in (execution.error_message or "")
        assert execution.model_calls == 0 and not execution.spending_reserved
    assert day(ledger) == (D(0), D(0), D(0))
    assert ledger.status(SCOPE).open_runs == ()


def test_a_budget_of_zero_still_runs_a_model_that_is_priced_at_zero(ledger):
    budget(ledger, "day", "0")
    h = harness(ScriptedMockProvider([tool_use(CALL), final("3")]), ledger, prices=FREE)
    execution = h.run()
    assert execution.succeeded and execution.budget_cap == D(0)
    assert settled(h) == [{"charged": "0", "currency": "USD", "cost_known": True}]
    assert day(ledger) == (D(0), D(0), D(0))


def test_a_model_without_a_price_is_not_free():
    """Unknown is never zero: no price is not a price of 0."""
    store_free = Harness(ScriptedMockProvider([final("x")]), prices=PriceTable(), model=MODEL)
    assert store_free.runtime._spends_nothing(_execution(store_free)) is False


def _execution(h: Harness):
    return h.run()  # a finished record is enough: only its model is read


def test_a_router_is_free_only_if_every_route_is(ledger):
    budget(ledger, "day", "0")

    def router(*models: str) -> tuple[RoutingProvider, list[ScriptedMockProvider]]:
        providers = [
            ScriptedMockProvider([final("ok").model_copy(update={"model": model})], model=model)
            for model in models
        ]
        routes = [
            Route(name=f"r{n}", provider=provider, model=model)
            for n, (provider, model) in enumerate(zip(providers, models, strict=True))
        ]
        return RoutingProvider(routes), providers

    prices = table(("local", "0"), ("hosted", "3"))
    mixed, behind = router("local", "hosted")
    assert candidate_models(mixed, "anything") == (("mock", "local"), ("mock", "hosted"))
    execution = harness(mixed, ledger, prices=prices).run()
    # The first route is free, and a retry could fall back to the paid one.
    assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "workspace_budget")
    assert [provider.requests for provider in behind] == [[], []]

    free, behind = router("local", "local")
    assert harness(free, ledger, prices=prices).run().succeeded
    assert len(behind[0].requests) == 1


def test_a_run_limit_of_zero_under_a_budget_is_refused_before_the_call_too(ledger):
    budget(ledger, "day", "100")
    provider = ScriptedMockProvider([final("paid for")])
    execution = harness(provider, ledger, prices=PAID, max_cost="0").run()
    assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "workspace_budget")
    assert "the run's own cost limit" in (execution.error_message or "")
    assert provider.requests == [] and day(ledger) == (D(0), D(0), D(100))


# ================================================================ M3: between retries
def retrying(steps: int = 3) -> ExecutionLimits:
    return ExecutionLimits(max_provider_retries=steps)


def test_a_stop_between_two_provider_retries_makes_no_further_call():
    """Before: the stop was asked about once per iteration, so a stop file
    created after the first failed attempt was followed by every retry, and
    the run could end as completed."""
    stopped: list[str] = []

    class FailsThenStops(ScriptedMockProvider):
        async def complete(self, request: ModelRequest) -> ModelResponse:
            try:
                return await super().complete(request)
            finally:
                stopped.append("stop requested")

    provider = FailsThenStops([ProviderError("busy", retryable=True)] * 3 + [final("too late")])
    h = Harness(provider, limits=retrying(), stop_check=lambda: stopped[0] if stopped else None)
    execution = h.run()
    assert len(provider.requests) == 1
    assert (execution.state, execution.error_code) == (S.CANCELLED, "stopped")
    assert execution.cancel_source == "stop_file" and execution.result is None
    assert [e.data["attempt"] for e in h.sink.events if e.type is E.MODEL_INVOKED] == [1]


def test_a_cooperative_cancel_between_two_provider_retries_makes_no_further_call():
    token = CancellationToken()

    class FailsThenCancels(ScriptedMockProvider):
        async def complete(self, request: ModelRequest) -> ModelResponse:
            try:
                return await super().complete(request)
            finally:
                token.cancel("enough")

    provider = FailsThenCancels([ProviderError("busy", retryable=True)] * 3 + [final("too late")])
    execution = Harness(provider, limits=retrying()).run(cancel=token)
    assert len(provider.requests) == 1
    assert (execution.state, execution.error_code) == (S.CANCELLED, "cancelled")
    assert (execution.error_message, execution.cancel_source) == ("enough", "caller")


@pytest.mark.parametrize("how", ["stop", "cancel"])
@pytest.mark.parametrize("stream", [False, True])
def test_a_router_does_not_fall_back_to_the_next_route_after_a_stop_or_cancel(how, stream):
    token = CancellationToken()
    stopped: list[str] = []

    class Fails(ScriptedMockProvider):
        def _next_step(self, request: ModelRequest):
            if how == "stop":
                stopped.append("stop requested")
            else:
                token.cancel("enough")
            return super()._next_step(request)

    first = Fails([ProviderError("busy", retryable=True)], model="one")
    second = ScriptedMockProvider([final("from the fallback")], model="two")
    router = RoutingProvider(
        [
            Route(name="a", provider=first, model="one"),
            Route(name="b", provider=second, model="two"),
        ]
    )
    h = Harness(
        router,
        limits=retrying(1),
        stream=stream,
        stop_check=lambda: stopped[0] if stopped else None,
    )
    execution = h.run(cancel=token)
    assert len(first.requests) == 1 and second.requests == []
    assert execution.state is S.CANCELLED
    assert execution.error_code == ("stopped" if how == "stop" else "cancelled")


def test_without_a_stop_the_retry_still_happens():
    provider = ScriptedMockProvider([ProviderError("busy", retryable=True), final("ok")])
    checks: list[int] = []

    def check() -> None:
        checks.append(1)

    execution = Harness(provider, limits=retrying(1), stop_check=check).run()
    assert execution.succeeded and len(provider.requests) == 2
    # Asked before the run, before the first call and before the retry.
    assert len(checks) == 3


# ================================================================ M4: one lost call
# Long enough for the run to reach its first model call on a slow CI runner
# (Windows took over 50 ms once, timed out before reserving, and the ledger
# showed nothing spent). Slow never answers, so only this bounds each test.
LOST_CALL_TIMEOUT = 0.5


class Slow:
    """A provider whose answer never comes."""

    name = "mock"

    def __init__(self) -> None:
        self.started = threading.Event()
        self.requests: list[ModelRequest] = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        self.started.set()
        await asyncio.sleep(30)
        raise AssertionError("unreachable")


def worst_case(request: ModelRequest, per_million: str = "1") -> D:
    """Spelled out here: the request's size in bytes plus an allowance as
    input tokens, the output limit as output tokens, at the model's price."""
    size = len(request.model_dump_json().encode("utf-8"))
    tokens = size + LOST_CALL_TOKEN_ALLOWANCE + request.max_output_tokens
    return D(tokens) * D(per_million) / D(1_000_000)


def test_one_interrupted_model_call_does_not_take_the_whole_days_budget(ledger):
    """Before: with no per-run limit the run had reserved all 100, its cost
    became unknown when Ctrl-C abandoned the call, and unknown was charged as
    the whole reservation. One Ctrl-C locked the day."""
    budget(ledger, "day", "100")
    provider, token = Slow(), CancellationToken()
    h = harness(provider, ledger, prices=CHEAP)

    def press() -> None:
        assert provider.started.wait(timeout=10)
        token.interrupt("interrupted by the user (Ctrl-C)")

    presser = threading.Thread(target=press)
    presser.start()
    execution = h.run(cancel=token)
    presser.join(timeout=10)
    assert execution.state is S.CANCELLED and execution.budget_cap == D(100)
    # Still unknown, still not zero: the call may have been billed.
    assert execution.cost.total is None

    bound = worst_case(provider.requests[0])
    assert D(0) < bound < D("0.01")
    spent, reserved, left = day(ledger)
    assert (spent, reserved) == (bound, D(0)) and left == D(100) - bound
    assert [e["cost_known"] for e in settled(h)] == [False]
    # It is shown as an estimate, and a person can still release it.
    (estimate,) = ledger.status(SCOPE).estimates
    assert (estimate.cost, estimate.known_cost, estimate.charged) == (None, D(0), bound)
    # And the next run starts.
    after = harness(ScriptedMockProvider([final("ok")]), ledger, prices=CHEAP).run()
    assert after.succeeded


def test_a_timed_out_call_is_charged_its_worst_case_too(ledger):
    budget(ledger, "day", "100")
    provider = Slow()
    h = harness(
        provider, ledger, prices=CHEAP, limits=ExecutionLimits(timeout_seconds=LOST_CALL_TIMEOUT)
    )
    assert h.run().state is S.TIMED_OUT
    assert day(ledger)[0] == worst_case(provider.requests[0])


def test_a_lost_call_under_a_budget_is_not_retried_and_counts_its_worst_case(ledger):
    """Until ADR-0024, decision 47, the lost call was retried first, and this
    test counted the retry's answer on top of the worst case. Under a budget
    the retry is no longer sent: the lost call may have been billed."""
    budget(ledger, "day", "100")
    lost = ProviderError("the answer was lost", retryable=True, unmetered=True)
    provider = ScriptedMockProvider([lost, final("ok")])
    h = harness(provider, ledger, prices=CHEAP, limits=ExecutionLimits(max_provider_retries=1))
    execution = h.run()
    # Unknown cost under a budget still ends the run: that has not changed.
    assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "cost_unknown")
    assert len(provider.requests) == 1 and execution.usage.total_tokens == 0
    assert day(ledger)[0] == worst_case(provider.requests[0])


def test_after_an_answer_a_lost_call_counts_the_answer_and_the_worst_case(ledger):
    """What the test above used to hold, in the order that still happens:
    tokens that were reported and a lost call's worst case are both counted."""
    budget(ledger, "day", "100")
    lost = ProviderError("the answer was lost", retryable=True, unmetered=True)
    call = ToolCall(id="c1", name="calculator", arguments={"operation": "add", "a": 1, "b": 2})
    provider = ScriptedMockProvider([tool_use(call), lost, final("ok")])
    h = harness(provider, ledger, prices=CHEAP, limits=ExecutionLimits(max_provider_retries=1))
    execution = h.run()
    assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "cost_unknown")
    answered = D(execution.usage.total_tokens) / D(1_000_000)
    assert answered > 0 and len(provider.requests) == 2
    assert day(ledger)[0] == worst_case(provider.requests[1]) + answered


def test_a_call_whose_worst_case_is_above_the_reservation_is_not_made(ledger):
    """Until B10 the call was made, was lost, and was charged as the whole
    reservation (this test was ``test_a_worst_case_above_the_reservation_is_
    charged_as_the_reservation``). The worst case is now asked before the
    call, so no call that could be lost above its reservation goes out. That
    the ledger charges the smaller of the two is held by the test of the
    ledger below."""
    limits = ExecutionLimits(timeout_seconds=LOST_CALL_TIMEOUT)
    # At a dollar a token the worst case is thousands: read from a run that
    # no budget holds.
    unheld = Slow()
    assert Harness(unheld, limits=limits, prices=PAID, model=MODEL).run().state is S.TIMED_OUT
    assert worst_case(unheld.requests[0], "1000000") > D(100)

    budget(ledger, "day", "100")
    provider = Slow()
    execution = harness(provider, ledger, prices=PAID, limits=limits).run()
    # The run reserved the 100 that were left, and could not pay for a call.
    assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "workspace_budget")
    assert provider.requests == [] and not provider.started.is_set()
    assert day(ledger) == (D(0), D(0), D(100))


def test_a_model_with_no_price_is_not_called_so_no_call_to_it_is_lost(ledger):
    """Fail closed: where nothing bounds the call, nothing is assumed. Until
    B10 that meant a lost call to such a model was charged the whole
    reservation (``test_a_lost_call_with_no_price_is_still_charged_the_whole_
    reservation``). It now means the call is not made."""
    budget(ledger, "day", "100")
    provider = Slow()
    execution = harness(
        provider,
        ledger,
        prices=table(("another-model", "1")),
        limits=ExecutionLimits(timeout_seconds=LOST_CALL_TIMEOUT),
    ).run()
    assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "cost_unknown")
    assert provider.requests == [] and not provider.started.is_set()
    assert day(ledger) == (D(0), D(0), D(100))


def test_a_router_interrupted_before_any_route_answered_is_bounded_by_its_dearest_route(ledger):
    budget(ledger, "day", "100")
    slow = Slow()
    other = ScriptedMockProvider([final("unused")], model="dear")

    def routes() -> RoutingProvider:
        return RoutingProvider(
            [
                Route(name="a", provider=slow, model=MODEL),
                Route(name="b", provider=other, model="dear"),
            ]
        )

    limits = ExecutionLimits(timeout_seconds=LOST_CALL_TIMEOUT, max_provider_retries=0)
    h = harness(routes(), ledger, prices=table((MODEL, "1"), ("dear", "5")), limits=limits)
    assert h.run().state is S.TIMED_OUT
    spent = day(ledger)[0]
    # Bounded, by the price of the dearer route: five times the cheap one.
    assert D(0) < spent < D("0.05")
    cheap = harness(routes(), ledger, prices=table((MODEL, "1"), ("dear", "1")), limits=limits)
    assert cheap.run().state is S.TIMED_OUT
    assert day(ledger)[0] - spent == spent / 5
    # One route without a price: no bound, so under a budget no call. (Until
    # B10: the call was made, and its loss took the whole of what was left.)
    before, asked = day(ledger), len(slow.requests)
    unknown = harness(routes(), ledger, prices=table((MODEL, "1")), limits=limits).run()
    assert (unknown.state, unknown.error_code) == (S.BUDGET_EXHAUSTED, "cost_unknown")
    assert "no price for mock/dear" in (unknown.error_message or "")
    assert len(slow.requests) == asked and day(ledger) == before


def usage(cost: str | None, known: str = "0", ceiling: str | None = None) -> RunUsage:
    return RunUsage(
        state="cancelled",
        currency="USD",
        cost=None if cost is None else D(cost),
        known_cost=D(known),
        cost_ceiling=None if ceiling is None else D(ceiling),
    )


def reserve(store: SQLiteUsageStore, run: str, max_cost: object = None, **kw):
    return store.reserve(
        SCOPE,
        execution_id=run,
        currency=kw.pop("currency", "USD"),
        max_cost=max_cost,  # type: ignore[arg-type]
        timeout_seconds=kw.pop("timeout_seconds", 60.0),
        **kw,
    )


def test_the_ledger_charges_the_smaller_of_reservation_and_ceiling_never_under_the_known_cost(
    ledger,
):
    budget(ledger, "month", "1000")
    cases = [
        # (reserved, known, ceiling) -> charged
        (("10", "1", "3"), "3"),  # the ceiling, below the reservation
        (("10", "1", "30"), "10"),  # a ceiling above the reservation changes nothing
        (("10", "4", "3"), "4"),  # never less than what is known
        (("10", "1", None), "10"),  # no ceiling: the whole reservation, as before
        (("10", "12", None), "12"),
    ]
    for number, ((reserved, known, ceiling), charged) in enumerate(cases):
        reserve(ledger, f"exe_{number}", D(reserved))
        record = ledger.settle(SCOPE, f"exe_{number}", usage(None, known, ceiling))
        assert record.charged == D(charged), cases[number]
        assert record.cost is None
    # A known cost is the cost, whatever a ceiling says.
    reserve(ledger, "exe_known", D("10"))
    assert ledger.settle(SCOPE, "exe_known", usage("2", "2", "9")).charged == D(2)


# ================================================================ L1: a budget change is atomic
def test_a_budget_is_set_only_if_it_is_still_the_one_that_was_read(ledger, tmp_path):
    budget(ledger, "day", "100")
    seen = ledger.budgets(SCOPE)[0]
    budget(ledger, "day", "10")  # another command, in the meantime
    with pytest.raises(StorageError, match="changed by another command"):
        ledger.set_budget(
            SCOPE, "day", D(50), "USD", expected=seen, audit=entry(**{"from": "100 USD"})
        )
    with pytest.raises(StorageError, match="changed by another command"):
        ledger.set_budget(SCOPE, "day", D(50), "USD", expected=None, audit=entry())
    with pytest.raises(StorageError, match="changed by another command"):
        ledger.clear_budget(SCOPE, "day", expected=seen, audit=entry())
    with pytest.raises(StorageError, match="changed by another command"):
        ledger.set_budget(SCOPE, "month", D(5), "USD", expected=seen, audit=entry())
    # Nothing was written: not the budget, and not a record of a change.
    assert [(b.period, b.amount) for b in ledger.budgets(SCOPE)] == [("day", D(10))]
    log = SQLiteSecurityStore(ledger.path)
    assert len(log.list_records(SCOPE)) == 2 and log.verify(SCOPE).ok
    # With the budget as it is now, the change goes through.
    ledger.set_budget(SCOPE, "day", D(50), "USD", expected=ledger.budgets(SCOPE)[0], audit=entry())
    assert ledger.budgets(SCOPE)[0].amount == D(50)


def cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), stdout=out, stderr=err, stdin=io.StringIO())
    return code, out.getvalue(), err.getvalue()


def test_a_raise_that_looked_like_a_lowering_is_not_written_unconfirmed(monkeypatch, tmp_path):
    """`budget set day 50` reads 100 and decides it is lowering, which needs
    no confirmation. Before it writes, another command lowers the budget to
    10. Writing 50 now would be a raise nobody confirmed, recorded as
    "from 100"."""
    for key in list(os.environ):
        if key.startswith("VANTHOR_") or key == "ANTHROPIC_API_KEY":
            monkeypatch.delenv(key)
    db = tmp_path / "data" / "vanthor.db"
    prices = tmp_path / "prices.json"
    prices.write_text(
        json.dumps(
            {
                "currency": "USD",
                "prices": [{"model": MODEL, "input_per_million": "1", "output_per_million": "1"}],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("VANTHOR_DB_PATH", str(db))
    monkeypatch.setenv("VANTHOR_PRICE_TABLE", str(prices))
    assert cli("budget", "set", "day", "100", "--yes")[0] == EXIT_OK

    real_open = budget_cli.open_store

    def open_after_someone_else(path: Path) -> SQLiteUsageStore:
        monkeypatch.setattr(budget_cli, "open_store", real_open)
        assert cli("budget", "set", "day", "10")[0] == EXIT_OK  # a lowering: not asked about
        return real_open(path)

    monkeypatch.setattr(budget_cli, "open_store", open_after_someone_else)
    code, out, err = cli("budget", "set", "day", "50")  # no --yes: it believes it lowers
    assert code != EXIT_OK and "changed by another command" in err
    assert "->" not in out

    store = SQLiteUsageStore(db)
    assert [(b.period, b.amount) for b in store.budgets(SCOPE)] == [("day", D(10))]
    records = SQLiteSecurityStore(db).list_records(SCOPE)
    changes = [(r.data["from"], r.data["to"]) for r in records if r.type == BUDGET_CHANGED]
    # Every "from" is what the budget really was when the record was written.
    assert sorted(changes, key=str) == sorted([(None, "100 USD"), ("100 USD", "10 USD")], key=str)
    # Run again, it is seen for what it is: a raise, which needs a person.
    code, _, err = cli("budget", "set", "day", "50")
    assert code != EXIT_OK and "use --yes to confirm" in err


# ================================================================ L2: validate, then write
@pytest.mark.parametrize(
    "bad",
    [
        {"max_cost": D("-1")},
        {"max_cost": D("NaN")},
        {"max_cost": D("Infinity")},
        {"max_cost": 0.5},
        {"max_cost": "1"},
        {"currency": "usd"},
        {"currency": "DOLLARS"},
        {"currency": None},
        {"timeout_seconds": float("nan")},
        {"timeout_seconds": -1.0},
        {"timeout_seconds": "60"},
    ],
)
@pytest.mark.parametrize("with_budget", [False, True])
def test_a_reservation_with_a_value_that_cannot_be_stored_writes_nothing(ledger, bad, with_budget):
    """Before: a negative limit under a budget was written as the run's
    reservation. The row could not be read back, and from then on neither
    could the workspace's budget state: every later run failed."""
    if with_budget:
        budget(ledger, "day", "5")
    with pytest.raises(StorageError):
        reserve(ledger, "exe_bad", **bad)
    # Nothing was written, and the ledger still reads.
    status = ledger.status(SCOPE)
    assert status.open_runs == ()
    assert ledger.report(SCOPE, by="day", since_day="2000-01-01") == ()
    # The same ID is free, and a good reservation works.
    good = reserve(ledger, "exe_bad", D("1"))
    assert good.cap == (D("1") if with_budget else None)


def test_a_reservation_needs_an_execution_id(ledger):
    for bad in ("", None, 7):
        with pytest.raises(StorageError):
            reserve(ledger, bad)  # type: ignore[arg-type]


# ================================================================ L3: one currency per sum
def test_a_period_with_spending_in_another_currency_admits_nothing(tmp_path):
    now = [datetime(2026, 11, 26, 12, 0, tzinfo=UTC)]
    store = SQLiteUsageStore(tmp_path / "data" / "vanthor.db", clock=lambda: now[0])
    # Recorded while the price table was in euros, and no budget existed.
    reserve(store, "exe_eur", currency="EUR")
    store.settle(
        SCOPE,
        "exe_eur",
        RunUsage(state="completed", currency="EUR", cost=D("4"), known_cost=D("4")),
    )
    budget(store, "day", "5")
    budget(store, "month", "50")

    # Before: 4 EUR was added to a USD sum, and 1 "USD" was left.
    periods = {p.period: p for p in store.status(SCOPE).periods}
    assert periods["day"].other_currencies == ("EUR",) == periods["month"].other_currencies
    assert (periods["day"].spent, periods["day"].available) == (D(0), D(5))
    with pytest.raises(BudgetExceeded) as refused:
        reserve(store, "exe_usd", D("1"))
    assert "counted in EUR" in refused.value.message and "is in USD" in refused.value.message
    assert store.status(SCOPE).open_runs == ()

    # The next day the day has no such run, and the month still has.
    now[0] += timedelta(days=1)
    with pytest.raises(BudgetExceeded, match="the month budget"):
        reserve(store, "exe_usd", D("1"))
    now[0] += timedelta(days=10)  # December
    assert reserve(store, "exe_usd", D("1")).cap == D("1")


def test_a_run_in_another_currency_that_counts_for_nothing_blocks_nothing(tmp_path):
    store = SQLiteUsageStore(tmp_path / "data" / "vanthor.db")
    reserve(store, "exe_eur", currency="EUR")
    store.settle(
        SCOPE,
        "exe_eur",
        RunUsage(state="completed", currency="EUR", cost=D("0"), known_cost=D("0")),
    )
    budget(store, "day", "5")
    assert reserve(store, "exe_usd", D("1")).cap == D("1")


def test_budget_show_says_when_a_period_holds_another_currency(monkeypatch, tmp_path):
    for key in list(os.environ):
        if key.startswith("VANTHOR_") or key == "ANTHROPIC_API_KEY":
            monkeypatch.delenv(key)
    db = tmp_path / "data" / "vanthor.db"
    prices = tmp_path / "prices.json"
    prices.write_text(json.dumps({"currency": "USD", "prices": []}), encoding="utf-8")
    monkeypatch.setenv("VANTHOR_DB_PATH", str(db))
    monkeypatch.setenv("VANTHOR_PRICE_TABLE", str(prices))
    store = SQLiteUsageStore(db)
    reserve(store, "exe_eur", currency="EUR")
    store.settle(
        SCOPE,
        "exe_eur",
        RunUsage(state="completed", currency="EUR", cost=D("4"), known_cost=D("4")),
    )
    assert cli("budget", "set", "day", "5", "--yes")[0] == EXIT_OK
    code, out, _ = cli("budget", "show")
    assert code == EXIT_OK and "were counted in EUR" in out and "no run will be admitted" in out
    shown = json.loads(cli("budget", "show", "--json")[1])
    assert shown["budgets"][0]["other_currencies"] == ["EUR"]
