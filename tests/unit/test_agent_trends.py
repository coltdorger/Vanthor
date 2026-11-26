"""An agent's runs over time (ADR-0020, section 12.2).

The clock is handed to the store, so the test chooses the day. Nothing here
depends on today's date.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from vanthor.core.errors import StorageError
from vanthor.memory import Scope
from vanthor.memory.agents import (
    MAX_TREND_PERIODS,
    AgentConfig,
    TaskOutcome,
    bucket_start,
    period_starts,
)
from vanthor.memory.retention import PruneRequest
from vanthor.memory.sqlite_agents import SQLiteAgentStore
from vanthor.memory.sqlite_retention import SQLiteRetention

SCOPE = Scope(user_id="local", workspace_id="alpha")
OTHER = Scope(user_id="local", workspace_id="beta")
# A Thursday, at noon UTC.
START = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)
ACTOR = "os:test"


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
def store(db: Path, clock: Clock) -> SQLiteAgentStore:
    store = SQLiteAgentStore(db, clock=clock)
    for scope in (SCOPE, OTHER):
        for name in ("a", "b"):
            store.create_agent(
                scope,
                name,
                AgentConfig(tools=("calculator",), max_attempts=3),
                actor=ACTOR,
                confirmation="preapproved",
            )
    return store


def run(
    store: SQLiteAgentStore,
    clock: Clock,
    *,
    agent: str = "a",
    scope: Scope = SCOPE,
    seconds: float = 2.0,
    **outcome: object,
) -> None:
    """One task of ``agent``, claimed now and ended ``seconds`` later."""
    task = store.enqueue(scope, agent, "work", actor=ACTOR, max_attempts=1)
    record = store.get_agent(scope, agent)
    assert record is not None
    held = store.claim(scope, task.id, worker="wrk_a", agent_revision=record.revision)
    assert held is not None
    clock.advance(seconds=seconds)
    fields = {"state": "completed", "execution_id": "exe_1", "result": "done", **outcome}
    assert store.finish(
        scope, task.id, held.lease_token, TaskOutcome.model_validate(fields)
    ).accepted


def failed(**fields: object) -> dict[str, object]:
    return {"state": "failed", "result": None, "error_code": "provider_error", **fields}


# ================================================================ periods
def test_a_day_is_a_utc_day_and_a_week_starts_on_a_utc_monday():
    assert bucket_start(START, "day") == datetime(2026, 11, 26, tzinfo=UTC)
    assert bucket_start(START, "week") == datetime(2026, 11, 23, tzinfo=UTC)
    monday = datetime(2026, 11, 23, tzinfo=UTC)
    assert bucket_start(monday, "week") == monday
    assert bucket_start(monday - timedelta(microseconds=1), "week") == monday - timedelta(days=7)
    # The same moment, written in another zone, is in the same period:
    # 23:30 on Wednesday in New York is Thursday in UTC.
    new_york = datetime(2026, 11, 25, 23, 30, tzinfo=timezone(timedelta(hours=-5)))
    assert bucket_start(new_york, "day") == datetime(2026, 11, 26, tzinfo=UTC)


def test_the_periods_are_the_last_n_oldest_first_and_end_with_the_current_one():
    days = period_starts(START, "day", 3)
    assert [f"{day:%Y-%m-%d}" for day in days] == ["2026-11-24", "2026-11-25", "2026-11-26"]
    weeks = period_starts(START, "week", 2)
    assert [f"{week:%Y-%m-%d}" for week in weeks] == ["2026-11-16", "2026-11-23"]
    assert period_starts(START, "day", 1) == (datetime(2026, 11, 26, tzinfo=UTC),)


# ================================================================ trends
def test_a_trend_shows_a_change_a_total_hides(store, clock):
    # Two good days, then a day on which everything fails.
    for _ in range(2):
        for _ in range(3):
            run(store, clock)
        clock.advance(days=1)
    for _ in range(3):
        run(store, clock, **failed())
    (total,) = store.metrics(SCOPE, agent_id="a")
    assert total.success_rate == pytest.approx(6 / 9)
    (trend,) = store.trends(SCOPE, by="day", periods=3, agent_id="a")
    assert trend.agent_id == "a" and trend.by == "day"
    assert [period.key for period in trend.periods] == ["2026-11-26", "2026-11-27", "2026-11-28"]
    assert [period.metrics.success_rate for period in trend.periods] == [1.0, 1.0, 0.0]
    assert [period.metrics.runs for period in trend.periods] == [3, 3, 3]
    # A task belongs to no period: a period counts runs only.
    assert all(count == 0 for p in trend.periods for _status, count in p.metrics.tasks)


def test_a_period_with_no_run_is_in_the_trend(store, clock):
    run(store, clock)
    clock.advance(days=3)
    run(store, clock)
    (trend,) = store.trends(SCOPE, by="day", periods=5, agent_id="a")
    assert [period.metrics.runs for period in trend.periods] == [0, 1, 0, 0, 1]
    gap = trend.periods[2].metrics
    assert gap.success_rate is None and gap.average_seconds is None and gap.costs == ()
    # A run from before the first period is in none of them.
    (short,) = store.trends(SCOPE, by="day", periods=2, agent_id="a")
    assert [period.metrics.runs for period in short.periods] == [0, 1]


def test_a_run_is_in_the_period_it_started_in(store, clock):
    clock.now = datetime(2026, 11, 26, 23, 59, 59, tzinfo=UTC)
    run(store, clock, seconds=30.0)
    assert clock.now.day == 27
    (trend,) = store.trends(SCOPE, by="day", periods=2, agent_id="a")
    assert [period.metrics.runs for period in trend.periods] == [1, 0]
    assert trend.periods[0].metrics.average_seconds == pytest.approx(30.0)


def test_weeks_add_up_the_days_in_them(store, clock):
    run(store, clock)  # Thursday 26
    clock.advance(days=3)  # Sunday 29: the same week
    run(store, clock, **failed())
    clock.advance(days=1)  # Monday 30: the next
    run(store, clock)
    (trend,) = store.trends(SCOPE, by="week", periods=2, agent_id="a")
    assert [period.key for period in trend.periods] == ["2026-11-23", "2026-11-30"]
    assert [(p.metrics.runs, p.metrics.completed) for p in trend.periods] == [(2, 1), (1, 1)]


def test_costs_are_decimals_per_currency_and_unknown_is_not_zero(store, clock):
    run(store, clock, currency="USD", cost=Decimal("0.10"), model_calls=1)
    run(store, clock, currency="USD", cost=Decimal("0.20"), model_calls=1)
    run(store, clock, currency="EUR", cost=Decimal("5"), model_calls=1)
    run(store, clock, model_calls=2)  # made calls, cost not known
    (trend,) = store.trends(SCOPE, by="day", periods=1, agent_id="a")
    (today,) = trend.periods
    # 0.10 + 0.20 is 0.30 exactly, and the euros are not added to the dollars.
    assert today.metrics.costs == (("EUR", Decimal("5")), ("USD", Decimal("0.30")))
    assert today.metrics.cost_unknown == 1 and today.metrics.model_calls == 5


def test_handed_back_and_abandoned_runs_are_counted_as_in_the_totals(store, clock):
    run(store, clock)
    # Handed back: it did nothing, and is in none of the rates.
    task = store.enqueue(SCOPE, "a", "work", actor=ACTOR)
    record = store.get_agent(SCOPE, "a")
    assert record is not None
    held = store.claim(SCOPE, task.id, worker="wrk_a", agent_revision=record.revision)
    assert held is not None
    store.finish(
        SCOPE,
        task.id,
        held.lease_token,
        TaskOutcome(state="budget_exhausted", attempted=False, error_code="workspace_budget"),
    )
    (trend,) = store.trends(SCOPE, by="day", periods=1, agent_id="a")
    (total,) = store.metrics(SCOPE, agent_id="a")
    today = trend.periods[0].metrics
    assert (today.runs, today.completed, today.handed_back) == (1, 1, 1)
    assert (today.runs, today.handed_back, today.success_rate) == (
        total.runs,
        total.handed_back,
        total.success_rate,
    )


def test_every_agent_has_a_line_and_one_can_be_asked_for(store, clock):
    run(store, clock, agent="a")
    run(store, clock, agent="b", **failed())
    run(store, clock, agent="a", scope=OTHER)
    trends = store.trends(SCOPE, by="day", periods=1)
    assert [(t.agent_id, t.periods[0].metrics.runs) for t in trends] == [("a", 1), ("b", 1)]
    assert trends[1].periods[0].metrics.success_rate == 0.0
    assert store.trends(SCOPE, by="day", periods=1, agent_id="nobody") == ()


def test_the_number_of_periods_is_bounded(store):
    assert len(store.trends(SCOPE, by="day", periods=MAX_TREND_PERIODS)[0].periods) == 90
    for bad in (0, MAX_TREND_PERIODS + 1):
        with pytest.raises(StorageError, match="1 to 90 periods"):
            store.trends(SCOPE, by="day", periods=bad)


def test_a_store_that_only_looks_can_show_a_trend(store, clock, db):
    run(store, clock)
    reader = SQLiteAgentStore(db, clock=clock, read_only=True)
    assert reader.trends(SCOPE, by="week", periods=1, agent_id="a") == store.trends(
        SCOPE, by="week", periods=1, agent_id="a"
    )


# ================================================================ after a prune
def test_the_totals_say_how_far_back_they_go_and_a_pruned_run_is_in_no_figure(store, clock, db):
    first = clock.now
    run(store, clock)
    clock.advance(days=40)
    second = clock.now
    run(store, clock, **failed())
    (before,) = store.metrics(SCOPE, agent_id="a")
    assert before.oldest_run_at == first and before.runs == 2
    SQLiteRetention(db, clock=clock).prune(
        SCOPE,
        PruneRequest(tasks_before=clock.now - timedelta(days=30)),
        actor=ACTOR,
        confirmation="preapproved",
    )
    (after,) = store.metrics(SCOPE, agent_id="a")
    assert after.oldest_run_at == second and (after.runs, after.completed) == (1, 0)
    (trend,) = store.trends(SCOPE, by="day", periods=60, agent_id="a")
    assert sum(period.metrics.runs for period in trend.periods) == 1
    (idle,) = store.metrics(SCOPE, agent_id="b")
    assert idle.oldest_run_at is None
