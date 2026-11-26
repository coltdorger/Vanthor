"""A budget per agent, on the workspace's reservation (ADR-0020, section 12.3).

The ledger is the v0.4 one. What these tests add is the agent: a run is
recorded under its agent's name and admitted only if the agent's own day and
month have room too. Time is handed in.
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest
from pydantic import ValidationError

from vanthor.core.errors import AgentBudgetExceeded, BudgetExceeded, StorageError
from vanthor.memory import Scope
from vanthor.memory.agents import AGENT_BUDGET_CODE, AgentConfig
from vanthor.memory.audit import BUDGET_CHANGED, AuditEntry
from vanthor.memory.sqlite import MIGRATIONS, SQLiteSessionStore
from vanthor.memory.sqlite_usage import SQLiteUsageStore, read_agent_periods
from vanthor.memory.usage import (
    AgentAllowance,
    AgentSpending,
    PeriodStatus,
    RunUsage,
    SpendingLedger,
)

SCOPE = Scope(user_id="local", workspace_id="alpha")
OTHER = Scope(user_id="local", workspace_id="beta")
START = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)
REPORTER = AgentAllowance(agent_id="reporter", day=D("1.00"), month=D("5.00"))


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "data" / "vanthor.db"


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def ledger(db: Path, clock: Clock) -> SQLiteUsageStore:
    return SQLiteUsageStore(db, clock=clock)


def reserve(
    store: SQLiteUsageStore,
    run: str,
    max_cost: str | None = None,
    *,
    currency: str = "USD",
    scope: Scope = SCOPE,
    free: bool = False,
):
    return store.reserve(
        scope,
        execution_id=run,
        currency=currency,
        max_cost=None if max_cost is None else D(max_cost),
        timeout_seconds=60,
        spends_nothing=free,
    )


def settle(
    store: SQLiteUsageStore, run: str, cost: str | None, *, known: str = "0", currency: str = "USD"
) -> None:
    store.settle(
        SCOPE,
        run,
        RunUsage(
            state="completed",
            currency=currency,
            cost=None if cost is None else D(cost),
            known_cost=D(cost) if cost is not None else D(known),
        ),
    )


def spend(store: SQLiteUsageStore, run: str, cost: str, **kw: str) -> None:
    reserve(store, run, **kw)
    settle(store, run, cost, **kw)


def left(store: SQLiteUsageStore, allowance: AgentAllowance = REPORTER) -> dict[str, D]:
    return {
        period.period: period.available
        for period in store.agent_periods(SCOPE, allowance, currency="USD")
    }


def set_budget(store: SQLiteUsageStore, period: str, amount: str) -> None:
    store.set_budget(
        SCOPE,
        period,  # type: ignore[arg-type]
        D(amount),
        "USD",
        expected=None,
        audit=AuditEntry(type=BUDGET_CHANGED, actor="os:test"),
    )


# ================================================================ the shape
def test_the_ledger_can_be_bound_to_an_agent_and_stays_a_ledger(ledger):
    assert isinstance(ledger, AgentSpending)
    bound = ledger.for_agent(REPORTER)
    # The same kind of store, not a wrapper: a run reserves and settles with
    # it exactly as with any ledger.
    assert type(bound) is SQLiteUsageStore and isinstance(bound, SpendingLedger)
    assert bound.path == ledger.path


def test_an_allowance_is_an_agent_and_non_negative_amounts():
    assert REPORTER.limited and REPORTER.amount("day") == D("1.00")
    assert not AgentAllowance(agent_id="reporter").limited
    assert AgentAllowance(agent_id="reporter").amount("month") is None
    for bad in (
        {"agent_id": "not an id"},
        {"agent_id": "reporter", "day": D("-1")},
        {"agent_id": "reporter", "month": D("NaN")},
    ):
        with pytest.raises(ValidationError):
            AgentAllowance.model_validate(bad)
    config = AgentConfig(tools=("calculator",), budget_day=D("0.5"))
    assert config.budget_day == D("0.5") and config.budget_month is None
    with pytest.raises(ValidationError):
        AgentConfig(budget_month=D("-0.01"))
    # An agent stored before the fields existed reads back with neither.
    old = AgentConfig().model_dump()
    del old["budget_day"], old["budget_month"]
    assert AgentConfig.model_validate(old).budget_day is None


# ================================================================ admission
def test_a_run_reserves_the_smallest_of_its_limit_and_what_its_agent_has_left(ledger):
    bound = ledger.for_agent(REPORTER)
    assert reserve(bound, "r1", "0.30").cap == D("0.30")
    # No limit of its own: all that is left of the day.
    assert reserve(bound, "r2").cap == D("0.70")
    with pytest.raises(AgentBudgetExceeded) as refused:
        reserve(bound, "r3", "0.10")
    assert refused.value.code == AGENT_BUDGET_CODE
    message = refused.value.message
    assert "day budget of 1 USD of agent reporter" in message and "nothing left" in message
    assert "2026-11-26" in message and "reserved by runs that have not finished" in message
    # A refusal wrote nothing.
    assert left(ledger) == {"day": D("0"), "month": D("4.00")}


def test_an_agents_budget_is_a_kind_of_budget_refusal_for_the_runtime():
    assert issubclass(AgentBudgetExceeded, BudgetExceeded)
    assert AgentBudgetExceeded.code != BudgetExceeded.code


def test_settling_gives_back_what_was_not_spent_and_the_day_resets(ledger, clock):
    bound = ledger.for_agent(REPORTER)
    reserve(bound, "r1")
    assert left(ledger)["day"] == D("0")
    settle(bound, "r1", "0.25")
    assert left(ledger) == {"day": D("0.75"), "month": D("4.75")}
    clock.advance(days=1)
    # A new UTC day has a new day's budget. The month keeps counting.
    assert left(ledger) == {"day": D("1.00"), "month": D("4.75")}
    spend(bound, "r2", "1.00")
    clock.advance(days=5)
    assert reserve(bound, "r3").cap == D("1.00")


def test_the_month_holds_an_agent_when_the_day_would_not(ledger, clock):
    bound = ledger.for_agent(AgentAllowance(agent_id="reporter", day=D("1"), month=D("1.50")))
    spend(bound, "r1", "1.00")
    clock.advance(days=1)
    assert reserve(bound, "r2").cap == D("0.50")
    settle(bound, "r2", "0.50")
    clock.advance(days=1)
    with pytest.raises(AgentBudgetExceeded, match=r"month budget of 1\.5 USD"):
        reserve(bound, "r3")
    clock.now = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    assert reserve(bound, "r4").cap == D("1")


def test_one_agents_spending_is_not_anothers(ledger):
    reporter = ledger.for_agent(REPORTER)
    other = ledger.for_agent(AgentAllowance(agent_id="checker", day=D("1.00")))
    spend(reporter, "r1", "1.00")
    with pytest.raises(AgentBudgetExceeded):
        reserve(reporter, "r2")
    assert reserve(other, "c1").cap == D("1.00")
    # A run at the terminal belongs to no agent, and counts for none.
    spend(ledger, "t1", "3.00")
    assert left(ledger, AgentAllowance(agent_id="checker", day=D("1.00")))["day"] == D("0")
    assert left(ledger)["month"] == D("4.00")
    # And another workspace's agent of the same name is another agent.
    assert reserve(reporter, "o1", scope=OTHER).cap == D("1.00")


def test_the_agent_can_only_narrow_what_the_workspace_admits(ledger):
    set_budget(ledger, "day", "0.40")
    bound = ledger.for_agent(REPORTER)
    # The workspace has less left than the agent: the workspace decides.
    assert reserve(bound, "r1").cap == D("0.40")
    with pytest.raises(BudgetExceeded) as refused:
        reserve(bound, "r2")
    assert refused.value.code == "workspace_budget"
    assert not isinstance(refused.value, AgentBudgetExceeded)
    # And the other way round: the agent has less than the workspace.
    settle(bound, "r1", "0")
    tight = ledger.for_agent(AgentAllowance(agent_id="reporter", day=D("0.10")))
    assert reserve(tight, "r3").cap == D("0.10")


def test_a_run_of_unknown_cost_is_charged_what_it_reserved_for_the_agent_too(ledger):
    bound = ledger.for_agent(REPORTER)
    reserve(bound, "r1", "0.60")
    settle(bound, "r1", None, known="0.05")
    # Unknown is never zero: the whole reservation counts.
    assert left(ledger)["day"] == D("0.40")


def test_a_reservation_that_was_never_settled_keeps_counting(ledger, clock):
    bound = ledger.for_agent(REPORTER)
    reserve(bound, "r1", "0.90")
    clock.advance(hours=3)
    # Hours past its run's time limit, and nobody settled it (the worker
    # was killed): it still counts in full, as in the workspace's budget.
    assert left(ledger)["day"] == D("0.10")
    assert reserve(bound, "r2").cap == D("0.10")
    with pytest.raises(AgentBudgetExceeded):
        reserve(bound, "r3")


def test_spending_in_another_currency_admits_nothing(ledger):
    bound = ledger.for_agent(REPORTER)
    spend(bound, "r1", "0.10", currency="EUR")
    with pytest.raises(AgentBudgetExceeded, match="two currencies can't be added"):
        reserve(bound, "r2")
    (day, _month) = ledger.agent_periods(SCOPE, REPORTER, currency="USD")
    assert day.other_currencies == ("EUR",) and day.spent == D("0")


def test_a_budget_of_zero_admits_only_a_run_that_can_spend_nothing(ledger):
    bound = ledger.for_agent(AgentAllowance(agent_id="reporter", day=D("0")))
    with pytest.raises(AgentBudgetExceeded, match="priced at 0"):
        reserve(bound, "r1")
    assert reserve(bound, "r2", free=True).cap == D("0")


def test_an_agent_without_a_budget_is_recorded_and_not_limited(ledger, db):
    bound = ledger.for_agent(AgentAllowance(agent_id="reporter"))
    assert reserve(bound, "r1").cap is None
    settle(bound, "r1", "9.00")
    assert reserve(bound, "r2", "0.25").cap is None
    reserve(ledger, "t1")
    connection = sqlite3.connect(db)
    rows = dict(connection.execute("SELECT execution_id, agent_id FROM usage_runs").fetchall())
    connection.close()
    assert rows == {"r1": "reporter", "r2": "reporter", "t1": ""}
    # So a budget that is set later counts what was spent before.
    assert left(ledger)["day"] == D("-8.00")
    with pytest.raises(AgentBudgetExceeded):
        reserve(ledger.for_agent(REPORTER), "r3")


def test_two_runs_at_once_cannot_reserve_more_than_the_agents_budget_together(db):
    """What the reservation is for. Two workers that both saw room go for
    it together: the write lock serves them one after the other, and the
    second one finds the first one's reservation."""
    clock = Clock()
    stores = [
        SQLiteUsageStore(db, clock=clock).for_agent(
            AgentAllowance(agent_id="reporter", day=D("1.00"))
        )
        for _ in range(4)
    ]
    together = threading.Barrier(len(stores))
    caps: list[D] = []
    refused: list[str] = []
    lock = threading.Lock()

    def start(number: int) -> None:
        together.wait(timeout=30)
        try:
            cap = reserve(stores[number], f"r{number}", "0.60").cap
        except AgentBudgetExceeded as exc:
            with lock:
                refused.append(exc.code)
            return
        with lock:
            assert cap is not None
            caps.append(cap)

    threads = [threading.Thread(target=start, args=(n,)) for n in range(len(stores))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    # However the four were ordered: 0.60, then the 0.40 that was left, then
    # nothing. Never more than the budget in all.
    assert sorted(caps) == [D("0.40"), D("0.60")] and sum(caps) == D("1.00")
    assert refused == [AGENT_BUDGET_CODE, AGENT_BUDGET_CODE]


# ================================================================ looking
def test_looking_at_an_agents_budget_changes_nothing(ledger, db, clock):
    spend(ledger.for_agent(REPORTER), "r1", "0.25")
    reserve(ledger.for_agent(REPORTER), "r2", "0.10")
    seen = read_agent_periods(db, SCOPE, REPORTER, currency="USD", now=clock.now)
    assert seen == ledger.agent_periods(SCOPE, REPORTER, currency="USD")
    day, month = seen
    assert isinstance(day, PeriodStatus)
    assert (day.period, day.key, day.spent, day.reserved, day.available) == (
        "day",
        "2026-11-26",
        D("0.25"),
        D("0.10"),
        D("0.65"),
    )
    assert (month.key, month.available) == ("2026-11", D("4.65"))
    assert ledger.agent_periods(SCOPE, AgentAllowance(agent_id="reporter"), currency="USD") == ()


def test_a_look_creates_no_file_and_reads_an_older_ledger_as_untouched(db, monkeypatch, clock):
    untouched = read_agent_periods(db, SCOPE, REPORTER, currency="USD", now=clock.now)
    assert [p.available for p in untouched] == [D("1.00"), D("5.00")]
    assert not db.exists() and not db.parent.exists()
    # A version 9 ledger has runs and no agent on them: nothing is
    # attributed to anyone, and the look says so without changing the file.
    with monkeypatch.context() as patch:
        patch.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:9])
        patch.setattr("vanthor.memory.sqlite.LATEST_VERSION", 9)
        SQLiteSessionStore(db)
    connection = sqlite3.connect(db)
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    columns = [row[1] for row in connection.execute("PRAGMA table_info(usage_runs)")]
    connection.close()
    assert version == 9 and "agent_id" not in columns
    seen = read_agent_periods(db, SCOPE, REPORTER, currency="USD", now=clock.now)
    assert [p.available for p in seen] == [D("1.00"), D("5.00")]
    connection = sqlite3.connect(db)
    assert connection.execute("PRAGMA user_version").fetchone()[0] == 9
    connection.close()


def test_a_bad_reservation_is_refused_before_anything_is_read(ledger):
    bound = ledger.for_agent(REPORTER)
    with pytest.raises(StorageError, match="three capital letters"):
        reserve(bound, "r1", currency="usd")
    assert left(ledger) == {"day": D("1.00"), "month": D("5.00")}
