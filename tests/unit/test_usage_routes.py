"""The route of a named chain on a usage line, and the report by route
(ADR-0024, section 13.4, migration 21)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from vanthor.memory import Scope
from vanthor.memory.sqlite import LATEST_VERSION, MIGRATIONS
from vanthor.memory.sqlite_agents import READABLE_VERSIONS
from vanthor.memory.sqlite_usage import SQLiteUsageStore
from vanthor.memory.usage import RunUsage, UsageLine

SCOPE = Scope(user_id="local", workspace_id="alpha")
OTHER = Scope(user_id="local", workspace_id="beta")
D = Decimal
DAY = "2026-12-08"


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "data" / "vanthor.db"


def clock() -> datetime:
    return datetime(2026, 12, 8, 12, 0, tzinfo=UTC)


def line(provider: str, model: str, route: str = "", cost: str | None = "0.01") -> UsageLine:
    return UsageLine(
        provider=provider,
        model=model,
        calls=1,
        input_tokens=100,
        output_tokens=10,
        cost=None if cost is None else D(cost),
        route=route,
    )


def settle(store: SQLiteUsageStore, run: str, *lines: UsageLine, scope: Scope = SCOPE) -> None:
    store.reserve(scope, execution_id=run, currency="USD", max_cost=None, timeout_seconds=60.0)
    known = sum((each.cost or D(0) for each in lines), D(0))
    complete = all(each.cost is not None for each in lines)
    store.settle(
        scope,
        run,
        RunUsage(
            state="completed",
            currency="USD",
            cost=known if complete else None,
            known_cost=known,
            lines=lines,
        ),
    )


def raw(db: Path, sql: str) -> list[tuple[object, ...]]:
    connection = sqlite3.connect(db)
    try:
        return connection.execute(sql).fetchall()
    finally:
        connection.close()


def test_migration_21_adds_one_column_and_nothing_else():
    migration = MIGRATIONS[20]
    assert migration.version == 21 and LATEST_VERSION >= 21
    assert migration.statements == (
        "ALTER TABLE usage_models ADD COLUMN route TEXT NOT NULL DEFAULT ''",
        "PRAGMA user_version = 21",
    )
    assert {20, 21} <= READABLE_VERSIONS


def test_a_line_is_stored_with_its_route_and_a_direct_call_with_none(db):
    store = SQLiteUsageStore(db, clock=clock)
    settle(
        store,
        "exe_1",
        line("hosta", "m", "chat/fast"),
        line("hostb", "m", "chat/backup"),
        line("mock", "m"),
    )
    assert raw(db, "SELECT provider, route FROM usage_models ORDER BY provider") == [
        ("hosta", "chat/fast"),
        ("hostb", "chat/backup"),
        ("mock", ""),
    ]


def test_the_report_by_route_is_a_line_per_day_and_route(db):
    store = SQLiteUsageStore(db, clock=clock)
    settle(store, "exe_1", line("hosta", "m", "chat/fast", "0.02"))
    settle(
        store, "exe_2", line("hosta", "m", "chat/fast", "0.03"), line("hostb", "m", "chat/backup")
    )
    settle(store, "exe_3", line("bedrock", "ergo", "work/ergo", None))
    settle(store, "exe_4", line("mock", "m", "", "0.05"))
    settle(store, "exe_other", line("hosta", "m", "chat/fast", "9"), scope=OTHER)

    rows = store.report(SCOPE, by="route", since_day="2026-12-01")
    assert [
        (r.day, r.route, r.runs, r.calls, r.known_cost, r.unknown, r.currency) for r in rows
    ] == [
        (DAY, "", 1, 1, D("0.05"), 0, "USD"),
        (DAY, "chat/backup", 1, 1, D("0.01"), 0, "USD"),
        (DAY, "chat/fast", 2, 2, D("0.05"), 0, "USD"),
        # An unknown cost is never shown as 0: the row says one entry is unknown.
        (DAY, "work/ergo", 1, 1, D("0"), 1, "USD"),
    ]
    assert all(r.provider == "" and r.model == "" for r in rows)
    # The rows of a day add up to the day.
    (day,) = store.report(SCOPE, by="day", since_day="2026-12-01")
    assert sum(r.calls for r in rows) == day.calls
    assert sum((r.known_cost for r in rows), D(0)) == day.known_cost
    # Another workspace's lines are another workspace's.
    (other,) = store.report(OTHER, by="route", since_day="2026-12-01")
    assert (other.route, other.known_cost) == ("chat/fast", D("9"))
    # The other reports are what they were.
    by_model = store.report(SCOPE, by="model", since_day="2026-12-01")
    assert all(r.route == "" for r in by_model) and len(by_model) == 4


def test_a_version_20_database_is_migrated_and_its_lines_have_no_route(db, monkeypatch):
    with monkeypatch.context() as older:
        older.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:20])
        older.setattr("vanthor.memory.sqlite.LATEST_VERSION", 20)
        old = SQLiteUsageStore(db, clock=clock)
        assert raw(db, "PRAGMA user_version") == [(20,)]
        # A report by route of a database from before the column: every
        # line without a route, which is true of it.
        with older.context() as patched:
            patched.setattr(
                "vanthor.memory.sqlite_usage.SQLiteUsageStore.settle", _settle_as_version_20
            )
            settle(old, "exe_old", line("mock", "m", "", "0.04"))
        (row,) = old.report(SCOPE, by="route", since_day="2026-12-01")
        assert (row.route, row.known_cost, row.calls) == ("", D("0.04"), 1)
    store = SQLiteUsageStore(db, clock=clock)
    assert raw(db, "PRAGMA user_version") == [(LATEST_VERSION,)]
    assert raw(db, "SELECT provider, route FROM usage_models") == [("mock", "")]
    settle(store, "exe_new", line("hosta", "m", "chat/fast"))
    rows = store.report(SCOPE, by="route", since_day="2026-12-01")
    assert [(r.route, r.known_cost) for r in rows] == [("", D("0.04")), ("chat/fast", D("0.01"))]


def _settle_as_version_20(self, scope, execution_id, usage):
    """What `settle` wrote before migration 21, for one line: enough to make
    a version 20 database that has a usage line."""
    connection = sqlite3.connect(self.path)
    try:
        (entry,) = usage.lines
        connection.execute(
            "UPDATE usage_runs SET status = 'settled', state = ?, cost = ?, known_cost = ?, "
            "charged = ?, model_calls = ?, input_tokens = ?, output_tokens = ?, finished_at = ? "
            "WHERE execution_id = ?",
            (
                usage.state,
                str(usage.cost),
                str(usage.known_cost),
                str(usage.known_cost),
                entry.calls,
                entry.input_tokens,
                entry.output_tokens,
                clock().isoformat(),
                execution_id,
            ),
        )
        connection.execute(
            "INSERT INTO usage_models (user_id, workspace_id, execution_id, provider, model, "
            "calls, input_tokens, output_tokens, unmetered_calls, cost) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                scope.user_id,
                scope.workspace_id,
                execution_id,
                entry.provider,
                entry.model,
                entry.calls,
                entry.input_tokens,
                entry.output_tokens,
                0,
                str(entry.cost),
            ),
        )
        connection.commit()
    finally:
        connection.close()
