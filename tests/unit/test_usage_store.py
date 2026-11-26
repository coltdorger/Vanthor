"""The spending ledger: budgets, reservations and reports (ADR-0018, slice 2)."""

from __future__ import annotations

import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from vanthor.core.errors import BudgetExceeded, StorageError
from vanthor.memory import Scope, SQLiteSecurityStore
from vanthor.memory.audit import BUDGET_CHANGED, BUDGET_RELEASED, AuditEntry
from vanthor.memory.sqlite_usage import SQLiteUsageStore, has_usage_tables, read_budgets
from vanthor.memory.usage import (
    BudgetStore,
    RunUsage,
    SpendingLedger,
    UsageLine,
    day_key,
    month_key,
)

SCOPE = Scope(user_id="local", workspace_id="alpha")
OTHER = Scope(user_id="local", workspace_id="beta")
D = Decimal


class Clock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "data" / "vanthor.db"


@pytest.fixture
def clock() -> Clock:
    return Clock(datetime(2026, 11, 26, 12, 0, tzinfo=UTC))


@pytest.fixture
def store(db: Path, clock: Clock) -> SQLiteUsageStore:
    return SQLiteUsageStore(db, clock=clock)


def entry(type_: str = BUDGET_CHANGED) -> AuditEntry:
    return AuditEntry(type=type_, actor="os:test", data={"period": "day"})


def current(store: SQLiteUsageStore, period: str, scope: Scope = SCOPE):
    """The stored budget for ``period``: what a change says it expects to replace."""
    return {budget.period: budget for budget in store.budgets(scope)}.get(period)


def set_budget(store: SQLiteUsageStore, period: str, amount: str, scope: Scope = SCOPE) -> None:
    store.set_budget(
        scope,
        period,  # type: ignore[arg-type]
        D(amount),
        "USD",
        expected=current(store, period, scope),
        audit=entry(),
    )


def reserve(store: SQLiteUsageStore, run: str, max_cost: str | None = None, **kw):
    return store.reserve(
        kw.pop("scope", SCOPE),
        execution_id=run,
        currency=kw.pop("currency", "USD"),
        max_cost=None if max_cost is None else D(max_cost),
        timeout_seconds=kw.pop("timeout_seconds", 60.0),
        **kw,
    )


def used(cost: str | None, known: str | None = None, state: str = "completed") -> RunUsage:
    known_cost = D(known if known is not None else (cost or "0"))
    return RunUsage(
        state=state,
        currency="USD",
        cost=None if cost is None else D(cost),
        known_cost=known_cost,
        lines=(
            UsageLine(
                provider="mock",
                model="m1",
                calls=2,
                input_tokens=100,
                output_tokens=20,
                cost=None if cost is None else D(cost),
            ),
        ),
    )


def periods(store: SQLiteUsageStore, scope: Scope = SCOPE) -> dict[str, tuple[D, D, D]]:
    return {p.period: (p.spent, p.reserved, p.available) for p in store.status(scope).periods}


# ---------------------------------------------------------------- protocols
def test_the_store_is_both_protocols(store):
    assert isinstance(store, SpendingLedger) and isinstance(store, BudgetStore)


def test_without_a_budget_a_run_is_recorded_and_not_limited(store):
    reservation = reserve(store, "exe_1", "0.50")
    assert reservation.cap is None
    record = store.settle(SCOPE, "exe_1", used("0.02"))
    assert (record.status, record.charged, record.reserved) == ("settled", D("0.02"), None)
    assert store.status(SCOPE).periods == ()


# ---------------------------------------------------------------- admission
def test_a_run_reserves_the_smallest_of_its_limit_and_what_is_left(store):
    set_budget(store, "day", "1.00")
    set_budget(store, "month", "5.00")
    assert reserve(store, "exe_1", "0.30").cap == D("0.30")
    # No limit of its own: everything the day has left.
    assert reserve(store, "exe_2").cap == D("0.70")
    assert periods(store)["day"] == (D(0), D("1.00"), D(0))
    assert periods(store)["month"] == (D(0), D("1.00"), D("4.00"))


def test_a_run_budget_caps_every_reservation(store):
    set_budget(store, "run", "0.10")
    set_budget(store, "day", "1.00")
    assert reserve(store, "exe_1").cap == D("0.10")
    assert reserve(store, "exe_2", "0.05").cap == D("0.05")
    assert reserve(store, "exe_3", "9").cap == D("0.10")


def test_a_run_budget_alone_limits_runs_and_nothing_else(store):
    set_budget(store, "run", "0.10")
    for number in range(5):
        assert reserve(store, f"exe_{number}").cap == D("0.10")


def test_a_budget_with_nothing_left_admits_nothing(store):
    set_budget(store, "day", "1.00")
    reserve(store, "exe_1")
    with pytest.raises(BudgetExceeded) as refused:
        reserve(store, "exe_2", "0.01")
    message = refused.value.message
    assert "day budget of 1 USD" in message and "2026-11-26 (UTC)" in message
    assert "1 reserved by runs that have not finished" in message
    # Nothing was written for the refused run.
    assert [run.execution_id for run in store.status(SCOPE).open_runs] == ["exe_1"]


def test_settling_gives_back_what_was_not_spent(store):
    set_budget(store, "day", "1.00")
    reserve(store, "exe_1")
    store.settle(SCOPE, "exe_1", used("0.25"))
    assert periods(store)["day"] == (D("0.25"), D(0), D("0.75"))
    assert reserve(store, "exe_2").cap == D("0.75")


def test_two_runs_at_once_cannot_reserve_more_than_the_budget_together(db):
    """The reservation is the whole point: admission is one transaction, so
    what concurrent runs hold never adds up to more than the budget."""
    store = SQLiteUsageStore(db)
    set_budget(store, "day", "1.00")
    caps: list[D] = []
    refused: list[str] = []
    barrier = threading.Barrier(8)

    def start(number: int) -> None:
        own = SQLiteUsageStore(db)  # one per thread, like one per process
        barrier.wait(timeout=10)
        try:
            cap = reserve(own, f"exe_{number}", "0.30").cap
        except BudgetExceeded as exc:
            refused.append(exc.message)
        else:
            assert cap is not None
            caps.append(cap)

    threads = [threading.Thread(target=start, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert sum(caps) == D("1.00") and len(caps) == 4 and len(refused) == 4
    assert sorted(caps) == [D("0.10"), D("0.30"), D("0.30"), D("0.30")]


def test_a_budget_of_zero_admits_runs_that_may_spend_nothing(store):
    set_budget(store, "day", "0")
    # A run that might spend is not admitted at all. Admitting it with a cap
    # of 0 would let it make one paid call first: the cap is checked after.
    for number, max_cost in enumerate((None, "5", "0")):
        with pytest.raises(BudgetExceeded, match="priced at 0") as refused:
            reserve(store, f"paid_{number}", max_cost)
        assert "the day budget" in refused.value.message
    # Nothing was written for them: no row, no reservation, nothing to settle.
    assert store.status(SCOPE).open_runs == ()
    assert store.report(SCOPE, by="day", since_day="2000-01-01") == ()
    with pytest.raises(StorageError, match="no reservation"):
        store.settle(SCOPE, "paid_0", used("0.01"))
    # Only a literal True says "this run spends nothing".
    with pytest.raises(BudgetExceeded):
        reserve(store, "truthy", spends_nothing="yes")

    assert reserve(store, "exe_1", spends_nothing=True).cap == D(0)
    store.settle(SCOPE, "exe_1", used("0"))
    assert reserve(store, "exe_2", "5", spends_nothing=True).cap == D(0)
    # Once something was spent after all, it is closed, to free runs too.
    store.settle(SCOPE, "exe_2", used("0.01"))
    with pytest.raises(BudgetExceeded):
        reserve(store, "exe_3", spends_nothing=True)


def test_a_run_limit_of_zero_under_a_budget_admits_only_runs_that_spend_nothing(store):
    set_budget(store, "day", "1.00")
    with pytest.raises(BudgetExceeded, match="the run's own cost limit"):
        reserve(store, "exe_1", "0")
    assert reserve(store, "exe_2", "0", spends_nothing=True).cap == D(0)
    set_budget(store, "run", "0")
    with pytest.raises(BudgetExceeded, match="the run budget"):
        reserve(store, "exe_3", "0.50")
    assert periods(store)["day"] == (D(0), D(0), D("1.00"))


def test_an_overspent_budget_admits_nothing(store):
    set_budget(store, "day", "0.10")
    reserve(store, "exe_1")
    # The call that crossed the line: a run can pass its cap by one call.
    store.settle(SCOPE, "exe_1", used("0.13"))
    assert periods(store)["day"] == (D("0.13"), D(0), D("-0.03"))
    with pytest.raises(BudgetExceeded):
        reserve(store, "exe_2")


def test_a_budget_in_another_currency_admits_nothing(store):
    set_budget(store, "day", "1.00")
    with pytest.raises(BudgetExceeded) as refused:
        reserve(store, "exe_1", currency="EUR")
    assert "is in USD" in refused.value.message and "EUR" in refused.value.message


def test_an_execution_can_reserve_only_once(store):
    reserve(store, "exe_1")
    with pytest.raises(StorageError):
        reserve(store, "exe_1")


# ---------------------------------------------------------------- UTC periods
def test_a_day_is_a_utc_day_and_a_month_a_utc_month(store, clock):
    set_budget(store, "day", "1.00")
    set_budget(store, "month", "1.50")
    clock.now = datetime(2026, 11, 30, 23, 59, 59, tzinfo=UTC)
    reserve(store, "exe_1")
    store.settle(SCOPE, "exe_1", used("0.90"))
    assert periods(store)["day"][0] == D("0.90")
    # One second later it is another day, and another month.
    clock.advance(seconds=1)
    assert periods(store) == {
        "day": (D(0), D(0), D("1.00")),
        "month": (D(0), D(0), D("1.50")),
    }
    assert reserve(store, "exe_2").cap == D("1.00")


def test_the_day_resets_but_the_month_keeps_counting(store, clock):
    set_budget(store, "day", "1.00")
    set_budget(store, "month", "1.50")
    reserve(store, "exe_1")
    store.settle(SCOPE, "exe_1", used("1.00"))
    clock.advance(days=1)
    assert reserve(store, "exe_2").cap == D("0.50")  # what the month has left


def test_period_keys_do_not_depend_on_the_local_time_zone():
    # 01:30 on the 27th in UTC+3 is still the 26th in UTC.
    from datetime import timezone

    local = datetime(2026, 11, 27, 1, 30, tzinfo=timezone(timedelta(hours=3)))
    assert day_key(local) == "2026-11-26" and month_key(local) == "2026-11"
    # And the last evening of a month in UTC-8 is already the next month.
    west = datetime(2026, 11, 30, 20, 0, tzinfo=timezone(timedelta(hours=-8)))
    assert day_key(west) == "2026-12-01" and month_key(west) == "2026-12"


# ---------------------------------------------------------------- unknown is never zero
def test_a_run_of_unknown_cost_is_charged_what_it_reserved(store):
    set_budget(store, "day", "1.00")
    reserve(store, "exe_1", "0.40")
    record = store.settle(SCOPE, "exe_1", used(None, known="0.05", state="budget_exhausted"))
    assert (record.cost, record.known_cost, record.charged) == (None, D("0.05"), D("0.40"))
    assert periods(store)["day"] == (D("0.40"), D(0), D("0.60"))


def test_a_reservation_that_is_never_settled_keeps_counting(store, clock):
    set_budget(store, "day", "1.00")
    reserve(store, "exe_dead", "0.40", timeout_seconds=60)
    clock.advance(hours=3)
    assert periods(store)["day"] == (D(0), D("0.40"), D("0.60"))
    (abandoned,) = store.status(SCOPE).open_runs
    assert abandoned.is_estimate(clock.now)


def test_release_counts_only_the_known_part_and_is_recorded(store, clock, db):
    set_budget(store, "day", "1.00")
    reserve(store, "exe_1", "0.40")
    store.settle(SCOPE, "exe_1", used(None, known="0.05"))
    assert [run.execution_id for run in store.status(SCOPE).estimates] == ["exe_1"]
    released = store.release(SCOPE, "exe_1", audit=entry(BUDGET_RELEASED))
    assert (released.status, released.charged) == ("released", D("0.05"))
    assert periods(store)["day"] == (D("0.05"), D(0), D("0.95"))
    assert store.status(SCOPE).estimates == ()
    log = SQLiteSecurityStore(db)
    assert log.list_records(SCOPE)[-1].type == BUDGET_RELEASED and log.verify(SCOPE).ok


def test_a_live_reservation_and_an_exact_charge_cannot_be_released(store, clock):
    set_budget(store, "day", "1.00")
    reserve(store, "exe_live", "0.10", timeout_seconds=60)
    with pytest.raises(StorageError, match="may still be running"):
        store.release(SCOPE, "exe_live", audit=entry(BUDGET_RELEASED))
    store.settle(SCOPE, "exe_live", used("0.02"))
    with pytest.raises(StorageError, match="nothing to release"):
        store.release(SCOPE, "exe_live", audit=entry(BUDGET_RELEASED))
    with pytest.raises(StorageError, match="no run"):
        store.release(SCOPE, "exe_none", audit=entry(BUDGET_RELEASED))
    # After its time limit and the grace period, a dead run's can be.
    reserve(store, "exe_dead", "0.10", timeout_seconds=60)
    clock.advance(seconds=121)
    assert store.release(SCOPE, "exe_dead", audit=entry(BUDGET_RELEASED)).charged == D(0)


def test_a_run_that_was_released_too_early_can_still_report(store, clock):
    set_budget(store, "day", "1.00")
    reserve(store, "exe_1", "0.10", timeout_seconds=60)
    clock.advance(seconds=500)
    store.release(SCOPE, "exe_1", audit=entry(BUDGET_RELEASED))
    record = store.settle(SCOPE, "exe_1", used("0.07"))
    assert (record.status, record.charged) == ("settled", D("0.07"))


def test_settle_needs_a_reservation_and_happens_once(store):
    with pytest.raises(StorageError, match="no reservation"):
        store.settle(SCOPE, "exe_1", used("0.01"))
    reserve(store, "exe_1")
    store.settle(SCOPE, "exe_1", used("0.01"))
    with pytest.raises(StorageError, match="already settled"):
        store.settle(SCOPE, "exe_1", used("0.01"))


# ---------------------------------------------------------------- budgets
def test_budgets_are_set_changed_and_cleared_with_an_audit_record_each(store, db):
    set_budget(store, "day", "1.00")
    set_budget(store, "day", "2.50")
    set_budget(store, "month", "10")
    assert [(b.period, b.amount, b.currency) for b in store.budgets(SCOPE)] == [
        ("day", D("2.50"), "USD"),
        ("month", D("10"), "USD"),
    ]
    day = current(store, "day")
    store.clear_budget(SCOPE, "day", expected=day, audit=entry())
    assert [b.period for b in store.budgets(SCOPE)] == ["month"]
    with pytest.raises(StorageError, match="no day budget"):
        store.clear_budget(SCOPE, "day", expected=day, audit=entry())
    log = SQLiteSecurityStore(db)
    assert [r.type for r in log.list_records(SCOPE)] == [BUDGET_CHANGED] * 4
    assert log.verify(SCOPE).ok


def test_a_budget_must_be_a_real_amount(store):
    for bad in (D("-1"), D("NaN"), D("Infinity")):
        with pytest.raises(StorageError):
            store.set_budget(SCOPE, "day", bad, "USD", expected=None, audit=entry())
    with pytest.raises(StorageError):
        store.set_budget(SCOPE, "day", D(1), "dollars", expected=None, audit=entry())
    with pytest.raises(StorageError):
        store.set_budget(SCOPE, "week", D(1), "USD", expected=None, audit=entry())  # type: ignore[arg-type]
    assert store.budgets(SCOPE) == ()


def test_budgets_and_usage_belong_to_one_workspace(store):
    set_budget(store, "day", "1.00")
    reserve(store, "exe_1")
    # Another workspace has no budget, and the first one's runs are not its runs.
    assert store.budgets(OTHER) == () and reserve(store, "exe_2", scope=OTHER).cap is None
    assert store.status(OTHER).open_runs[0].execution_id == "exe_2"
    with pytest.raises(StorageError, match="no reservation"):
        store.settle(OTHER, "exe_1", used("0.01"))
    with pytest.raises(StorageError, match="no run"):
        store.release(OTHER, "exe_1", audit=entry(BUDGET_RELEASED))
    assert store.report(OTHER, by="day", since_day="2000-01-01") == ()
    set_budget(store, "day", "0.20", scope=OTHER)
    assert periods(store)["day"][2] == D(0) and periods(store, OTHER)["day"][2] == D("0.20")


def test_a_stored_amount_that_is_not_one_is_an_error_not_a_zero(store, db):
    set_budget(store, "day", "1.00")
    reserve(store, "exe_1")
    for statement in (
        "UPDATE workspace_budgets SET amount = 'lots'",
        "UPDATE workspace_budgets SET amount = '-5'",
    ):
        with sqlite3.connect(db) as connection:
            connection.execute(statement)
        connection.close()
        with pytest.raises(StorageError, match="stored"):
            reserve(store, "exe_2")
        with pytest.raises(StorageError):
            read_budgets(db, SCOPE)
    with sqlite3.connect(db) as connection:
        connection.execute("UPDATE workspace_budgets SET amount = '1'")
        connection.execute("UPDATE usage_runs SET reserved = 'NaN'")
    connection.close()
    with pytest.raises(StorageError, match="usage record"):
        reserve(store, "exe_3")


# ---------------------------------------------------------------- reading without creating
def test_reading_budgets_creates_and_migrates_nothing(db, tmp_path):
    assert read_budgets(db, SCOPE) == () and not has_usage_tables(db)
    assert not db.exists() and not db.parent.exists()
    # A database from before budgets existed has none, and is left as it was.
    old = tmp_path / "old.db"
    with sqlite3.connect(old) as connection:
        connection.execute("CREATE TABLE sessions (id TEXT)")
        connection.execute("PRAGMA user_version = 3")
    connection.close()
    assert read_budgets(old, SCOPE) == () and not has_usage_tables(old)
    with sqlite3.connect(old) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (3,)
    connection.close()


def test_read_budgets_sees_what_was_set(store, db):
    set_budget(store, "month", "3")
    assert [(b.period, b.amount) for b in read_budgets(db, SCOPE)] == [("month", D(3))]
    assert read_budgets(db, OTHER) == () and has_usage_tables(db)


# ---------------------------------------------------------------- reports
def test_reports_by_day_and_by_model_never_hide_an_unknown_cost(store, clock):
    reserve(store, "exe_1")
    store.settle(SCOPE, "exe_1", used("0.10"))
    reserve(store, "exe_2")
    store.settle(SCOPE, "exe_2", used(None, known="0.01"))
    clock.advance(days=1)
    reserve(store, "exe_3")
    store.settle(SCOPE, "exe_3", used("0.02"))
    reserve(store, "exe_open")  # not finished: in no report

    by_day = store.report(SCOPE, by="day", since_day="2026-11-01")
    assert [(r.day, r.runs, r.calls, r.input_tokens, r.known_cost, r.unknown) for r in by_day] == [
        ("2026-11-26", 2, 4, 200, D("0.11"), 1),
        ("2026-11-27", 1, 2, 100, D("0.02"), 0),
    ]
    by_model = store.report(SCOPE, by="model", since_day="2026-11-27")
    assert [(r.day, r.provider, r.model, r.runs, r.output_tokens) for r in by_model] == [
        ("2026-11-27", "mock", "m1", 1, 20)
    ]
    whole = store.report(SCOPE, by="model", since_day="2026-11-01")
    assert (whole[0].known_cost, whole[0].unknown, whole[0].currency) == (D("0.10"), 1, "USD")
