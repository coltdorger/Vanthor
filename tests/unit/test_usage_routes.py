"""The route of a named chain on a usage line, and the report by route
(ADR-0024, section 13.4, migration 21)."""

from __future__ import annotations

import inspect
import io
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from vanthor.cli.main import main
from vanthor.memory import Scope
from vanthor.memory.sqlite import LATEST_VERSION, MIGRATIONS
from vanthor.memory.sqlite_agents import READABLE_VERSIONS
from vanthor.memory.sqlite_usage import SQLiteUsageStore, read_report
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


def schema(db: Path) -> dict[tuple[str, str], object]:
    """Everything the database's schema is: each object's SQL, and each
    table's columns as SQLite reports them."""
    found: dict[tuple[str, str], object] = {}
    for kind, name, sql in raw(db, "SELECT type, name, sql FROM sqlite_master"):
        found[(str(kind), str(name))] = sql
        if kind == "table":
            found[("columns", str(name))] = raw(db, f"PRAGMA table_info('{name}')")
    return found


def at_version(monkeypatch: pytest.MonkeyPatch, db: Path, version: int) -> None:
    """Bring the database at ``db`` to schema ``version`` and no further."""
    with monkeypatch.context() as older:
        older.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:version])
        older.setattr("vanthor.memory.sqlite.LATEST_VERSION", version)
        SQLiteUsageStore(db, clock=clock)
    assert raw(db, "PRAGMA user_version") == [(version,)]


def test_migration_21_adds_one_column_and_nothing_else(db, monkeypatch):
    migration = MIGRATIONS[20]
    assert migration.version == 21 and LATEST_VERSION >= 21
    assert {20, 21} <= READABLE_VERSIONS

    # The real schema, before and after the migration ran on a real file.
    at_version(monkeypatch, db, 20)
    before = schema(db)
    raw(db, "PRAGMA foreign_keys = ON")
    at_version(monkeypatch, db, 21)
    after = schema(db)

    # No object appeared, none went away, and one changed: the table.
    assert after.keys() == before.keys()
    changed = sorted(key for key in after if after[key] != before[key])
    assert changed == [("columns", "usage_models"), ("table", "usage_models")]
    old_columns = before[("columns", "usage_models")]
    new_columns = after[("columns", "usage_models")]
    assert isinstance(old_columns, list) and isinstance(new_columns, list)
    # Every column that was there is there unchanged, in its place, and one
    # was added after them: route, text, not null, '' by default, no key.
    assert new_columns[:-1] == old_columns
    (_, name, kind, not_null, default, primary_key) = new_columns[-1]
    assert (name, kind, not_null, default, primary_key) == ("route", "TEXT", 1, "''", 0)
    # The key is still run, provider and model: the route is not part of it.
    key = sorted((position, column) for _, column, _, _, _, position in new_columns if position)
    assert [column for _, column in key][-2:] == ["provider", "model"]
    assert "route" not in [column for _, column in key]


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


# ================================================================ L2: a report only looks
def test_l2_a_report_reads_a_version_20_database_as_it_is(db, monkeypatch):
    """L2. ``vanthor usage`` opened a writing store, which migrated, so the
    statement for a database from before the column never ran outside a
    test that patched the migrations. Now the report only looks: the file
    stays at the version it has, and its lines have no route, which is
    true of them (ADR-0024, decisions 23 and 29)."""
    with monkeypatch.context() as older:
        older.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:20])
        older.setattr("vanthor.memory.sqlite.LATEST_VERSION", 20)
        old = SQLiteUsageStore(db, clock=clock)
        older.setattr("vanthor.memory.sqlite_usage.SQLiteUsageStore.settle", _settle_as_version_20)
        settle(old, "exe_old", line("mock", "m", "", "0.04"))
    assert raw(db, "PRAGMA user_version") == [(20,)]
    before = db.read_bytes()

    # Nothing is patched here: this is the code as a command runs it.
    (row,) = read_report(db, SCOPE, by="route", since_day="2026-12-01")
    assert (row.day, row.route, row.known_cost, row.calls, row.runs) == (DAY, "", D("0.04"), 1, 1)
    (by_day,) = read_report(db, SCOPE, by="day", since_day="2026-12-01")
    assert (by_day.calls, by_day.known_cost) == (1, D("0.04"))
    (by_model,) = read_report(db, SCOPE, by="model", since_day="2026-12-01")
    assert (by_model.provider, by_model.model) == ("mock", "m")
    assert read_report(db, OTHER, by="route", since_day="2026-12-01") == ()

    # And through the command, with the same file.
    monkeypatch.setenv("VANTHOR_DB_PATH", str(db))
    monkeypatch.setenv("VANTHOR_WORKSPACE_ID", SCOPE.workspace_id)
    for by, shown in (("route", "  -  1 run(s)"), ("day", "  1 run(s)"), ("model", "  mock/m  1")):
        out, err = io.StringIO(), io.StringIO()
        code = main(["usage", "--by", by, "--days", "3660"], stdout=out, stderr=err)
        assert code == 0, err.getvalue()
        assert shown in out.getvalue(), out.getvalue()

    # Nothing was migrated and not a byte was written.
    assert raw(db, "PRAGMA user_version") == [(20,)]
    assert db.read_bytes() == before
    assert "route" not in [column[1] for column in raw(db, "PRAGMA table_info('usage_models')")]


def test_l2_a_report_of_the_current_schema_is_the_store_s_report(db):
    store = SQLiteUsageStore(db, clock=clock)
    settle(store, "exe_1", line("hosta", "m", "chat/fast", "0.02"), line("mock", "m"))
    for by in ("day", "model", "route"):
        looked = read_report(db, SCOPE, by=by, since_day="2026-12-01")
        assert looked == store.report(SCOPE, by=by, since_day="2026-12-01") and looked


def test_l2_a_report_creates_nothing_and_can_not_write(tmp_path, monkeypatch):
    missing = tmp_path / "nowhere" / "vanthor.db"
    assert read_report(missing, SCOPE, by="route", since_day="2026-12-01") == ()
    monkeypatch.setenv("VANTHOR_DB_PATH", str(missing))
    out, err = io.StringIO(), io.StringIO()
    assert main(["usage", "--by", "route"], stdout=out, stderr=err) == 0
    assert "No recorded runs" in out.getvalue()
    assert not missing.exists() and not missing.parent.exists()
    # A database that has no ledger yet (another store made the file).
    bare = tmp_path / "bare.db"
    sqlite3.connect(bare).close()
    assert read_report(bare, SCOPE, by="day", since_day="2026-12-01") == ()
    # The function has no way to write: it opens the file for reading only.
    source = inspect.getsource(read_report)
    assert "read_only=True" in source and "write=False" in source and "prepare" not in source
