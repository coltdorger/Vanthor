"""The SQLite spending ledger (ADR-0018, slice 2).

Budgets and the usage of every recorded run, in the same file as sessions,
knowledge, policies and the audit log (migration 6 in
:mod:`vanthor.memory.sqlite`). The connection rules are that module's: one
connection per operation, explicit transactions, bound parameters only, the
scope in every key and every statement.

What is specific to this store:

* **Admission happens under the write lock.** :meth:`SQLiteUsageStore.reserve`
  begins with ``BEGIN IMMEDIATE``, then reads the budgets and everything
  already counted against them, then writes its reservation. Two runs that
  start together are admitted one after the other, and the second one sees
  the first one's reservation.
* **Amounts are text.** They are parsed into ``Decimal`` and added in Python.
  A ``SUM()`` in SQL would add floats.
* **Rows are untrusted when read back.** A stored amount that is not a
  non-negative decimal is a storage error, never a zero.
* **A budget change is written with its audit record**, in one transaction,
  by the same function that extends the chain for a policy change.
* **An agent's budget is checked by the same reservation** (ADR-0020, slice
  4). A store made with :meth:`SQLiteUsageStore.for_agent` writes the
  agent's ID into every row it reserves, and admits a run only if the
  agent's own day and month have room as well, in the transaction that
  checks the workspace's. There is no second ledger and no second rule for
  what an unknown cost or a second currency means.

The ledger itself is not a log and is not hash-chained: a run's row is
written when it reserves and rewritten when it settles. What must leave a
trace (a budget being set, raised, cleared, or an estimate released) is in
the audit log.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from vanthor.core.errors import (
    AgentBudgetExceeded,
    AssignmentBudgetExceeded,
    AssignmentBudgetHeld,
    BudgetExceeded,
    StorageError,
)
from vanthor.memory.audit import AuditEntry, AuditRecord
from vanthor.memory.sqlite import (
    DEFAULT_BUSY_TIMEOUT_SECONDS,
    Connection,
    SQLiteDatabase,
    schema_version,
)
from vanthor.memory.sqlite_security import append_record
from vanthor.memory.store import Scope
from vanthor.memory.usage import (
    AGENT_PERIODS,
    BUDGET_PERIODS,
    CURRENCY_PATTERN,
    RESERVATION_GRACE_SECONDS,
    AgentAllowance,
    AssignmentAllowance,
    AssignmentUsage,
    Budget,
    BudgetPeriod,
    BudgetStatus,
    CapSource,
    ChainUse,
    PeriodStatus,
    Reservation,
    RouteUse,
    RunRecord,
    RunUsage,
    UsageRow,
    day_key,
    month_key,
)

_SQL_TABLE_EXISTS = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?"
_SQL_GET_BUDGETS = (
    "SELECT period, amount, currency, updated_at FROM workspace_budgets "
    "WHERE user_id = ? AND workspace_id = ? ORDER BY period"
)
_SQL_UPSERT_BUDGET = (
    "INSERT INTO workspace_budgets (user_id, workspace_id, period, amount, currency, updated_at) "
    "VALUES (?, ?, ?, ?, ?, ?) "
    "ON CONFLICT (user_id, workspace_id, period) DO UPDATE SET "
    "amount = excluded.amount, currency = excluded.currency, updated_at = excluded.updated_at"
)
_SQL_DELETE_BUDGET = (
    "DELETE FROM workspace_budgets WHERE user_id = ? AND workspace_id = ? AND period = ?"
)
_SQL_RUN_COLUMNS = (
    "execution_id, started_at, finished_at, status, state, currency, reserved, expires_at, "
    "cost, known_cost, charged, model_calls, input_tokens, output_tokens, day"
)
_SQL_GET_RUN = (
    f"SELECT {_SQL_RUN_COLUMNS} FROM usage_runs "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND execution_id = ?"
)
_SQL_RUNS_OF_MONTH = (
    f"SELECT {_SQL_RUN_COLUMNS} FROM usage_runs "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND month = ? ORDER BY started_at, execution_id"
)
_SQL_OPEN_RUNS = (
    f"SELECT {_SQL_RUN_COLUMNS} FROM usage_runs "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND status = 'open' "
    "ORDER BY started_at, execution_id"
)
_SQL_RUNS_SINCE = (
    f"SELECT {_SQL_RUN_COLUMNS} FROM usage_runs "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND day >= ? ORDER BY day, started_at, execution_id"
)
# One agent's runs of a month: what its own budgets are compared with. Only
# a database at the version that has the column is asked (migration 10).
# This is the statement for a look at a database from before a row could
# name a second agent (versions 10 and 11).
_SQL_AGENT_RUNS_OF_MONTH_BEFORE_12 = (
    f"SELECT {_SQL_RUN_COLUMNS} FROM usage_runs "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND agent_id = ? AND month = ? "
    "ORDER BY started_at, execution_id"
)
# The same, with the runs the agent did for another agent's tree (ADR-0021,
# section 15.4): those carry the paying agent in ``agent_id`` and this one
# in ``also_agent_id``. A row is counted once per agent it names: no row
# names one agent twice (the reservation writes '' for a second name that
# equals the first).
#
# Two statements joined, not one with ``agent_id = ? OR also_agent_id = ?``:
# the index on the second name is partial (``WHERE also_agent_id != ''``,
# migration 12), and SQLite uses a partial index only when the statement
# itself proves the index's condition. A parameter proves nothing, so the
# second half says ``also_agent_id != ''`` in words. With the ``OR`` the
# index was never chosen (review of slice 2, checked with EXPLAIN QUERY
# PLAN in tests/unit/test_parallel_review.py).
_SQL_AGENT_RUNS_OF_MONTH = (
    f"SELECT {_SQL_RUN_COLUMNS} FROM usage_runs "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND agent_id = ? AND month = ? "
    f"UNION ALL SELECT {_SQL_RUN_COLUMNS} FROM usage_runs "
    "WHERE user_id = ? AND workspace_id = ? AND also_agent_id = ? AND also_agent_id != '' "
    "AND month = ? ORDER BY started_at, execution_id"
)
_SQL_INSERT_RUN = (
    "INSERT INTO usage_runs (user_id, workspace_id, execution_id, started_at, day, month, "
    "expires_at, status, state, currency, reserved, cost, known_cost, charged, model_calls, "
    "input_tokens, output_tokens, finished_at, agent_id, also_agent_id, assignment_id) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, 'open', '', ?, ?, NULL, '0', '0', 0, 0, 0, NULL, ?, ?, ?)"
)
# Every run that was a stage of one engineering assignment (ADR-0022,
# section 18), whatever day it started: an assignment's cost limit has no
# period. Only a database at the version that has the column is asked
# (migration 18). The statement says ``assignment_id != ''`` in words, so
# that SQLite may use the partial index (see ``_SQL_AGENT_RUNS_OF_MONTH``).
_SQL_ASSIGNMENT_RUNS = (
    f"SELECT {_SQL_RUN_COLUMNS} FROM usage_runs "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND assignment_id = ? AND assignment_id != '' "
    "ORDER BY started_at, execution_id"
)
_SQL_SETTLE_RUN = (
    "UPDATE usage_runs SET status = ?, state = ?, cost = ?, known_cost = ?, charged = ?, "
    "model_calls = ?, input_tokens = ?, output_tokens = ?, finished_at = ? "
    "WHERE user_id = ? AND workspace_id = ? AND execution_id = ?"
)
_SQL_RELEASE_RUN = (
    "UPDATE usage_runs SET status = 'released', charged = ?, finished_at = ? "
    "WHERE user_id = ? AND workspace_id = ? AND execution_id = ?"
)
_SQL_INSERT_MODEL = (
    "INSERT INTO usage_models (user_id, workspace_id, execution_id, provider, model, calls, "
    "input_tokens, output_tokens, unmetered_calls, cost, route) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_SQL_MODELS_SINCE = (
    "SELECT r.day, r.currency, m.provider, m.model, m.calls, m.input_tokens, m.output_tokens, "
    "m.cost, m.execution_id FROM usage_models AS m JOIN usage_runs AS r "
    "ON r.user_id = m.user_id AND r.workspace_id = m.workspace_id "
    "AND r.execution_id = m.execution_id "
    "WHERE m.user_id = ? AND m.workspace_id = ? AND r.day >= ? "
    "ORDER BY r.day, m.provider, m.model"
)
# The same lines with the route each is labelled with (ADR-0024, 13.4). The
# second statement is for a database from before the column existed, where
# no line has a route.
_SQL_ROUTES_SINCE = (
    "SELECT r.day, r.currency, m.route, m.calls, m.input_tokens, m.output_tokens, "
    "m.cost, m.execution_id FROM usage_models AS m JOIN usage_runs AS r "
    "ON r.user_id = m.user_id AND r.workspace_id = m.workspace_id "
    "AND r.execution_id = m.execution_id "
    "WHERE m.user_id = ? AND m.workspace_id = ? AND r.day >= ? "
    "ORDER BY r.day, m.route"
)
_SQL_ROUTES_SINCE_UNLABELLED = _SQL_ROUTES_SINCE.replace("m.route", "''")

# The labelled lines alone, for the count of runs that moved on within a
# chain (ADR-0024, section 7). No amount is read: this is a count of lines.
_SQL_ROUTE_LINES_SINCE = (
    "SELECT m.execution_id, m.route, m.calls, m.unmetered_calls FROM usage_models AS m "
    "JOIN usage_runs AS r ON r.user_id = m.user_id AND r.workspace_id = m.workspace_id "
    "AND r.execution_id = m.execution_id "
    "WHERE m.user_id = ? AND m.workspace_id = ? AND r.day >= ? AND m.route != '' "
    "ORDER BY m.route, m.execution_id"
)
_ZERO = Decimal(0)
# The schema version from which a ledger row names its agent.
_AGENT_COLUMN_VERSION = 10
# The schema version from which a ledger row can name a second agent.
_ALSO_COLUMN_VERSION = 12
# The schema version from which a ledger row names the assignment its run
# was a stage of.
_ASSIGNMENT_COLUMN_VERSION = 18
# The schema version from which a usage line names its route.
_ROUTE_COLUMN_VERSION = 21


def _now() -> datetime:
    return datetime.now(UTC)


def _text(amount: Decimal) -> str:
    """Fixed-point text with no exponent: what is stored for an amount."""
    return format(amount.normalize(), "f") if amount else "0"


def _amount(value: object, what: str) -> Decimal:
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        raise StorageError(f"{what} is not a stored amount") from None
    if not amount.is_finite() or amount < 0:
        raise StorageError(f"{what} is not a stored amount")
    return amount


def _optional(value: object, what: str) -> Decimal | None:
    return None if value is None else _amount(value, what)


class SQLiteUsageStore:
    """A :class:`~vanthor.memory.usage.SpendingLedger` and
    :class:`~vanthor.memory.usage.BudgetStore` in one SQLite file.

    Creating the store creates the file (and its directory) if needed and
    brings the schema up to date. It never keeps a connection open.
    """

    def __init__(
        self,
        path: Path,
        *,
        busy_timeout_seconds: float = DEFAULT_BUSY_TIMEOUT_SECONDS,
        clock: Callable[[], datetime] = _now,
        allowance: AgentAllowance | None = None,
        also: AgentAllowance | None = None,
        assignment: AssignmentAllowance | None = None,
    ) -> None:
        self._database = SQLiteDatabase(
            path, busy_timeout_seconds=busy_timeout_seconds, label="usage database"
        )
        self._busy_timeout = busy_timeout_seconds
        self._clock = clock
        # Whose runs this store admits: None for a run at the terminal.
        self._allowance = allowance
        # A second agent the same runs are counted against (delegated work:
        # the agent that runs it, next to the agent that pays). Never the
        # same agent twice, and never without a first.
        self._also = (
            also
            if allowance is not None and also is not None and also.agent_id != allowance.agent_id
            else None
        )
        # The engineering assignment these runs are stages of, and what
        # all its runs may cost together (ADR-0022, section 18). None for
        # every other run.
        self._assignment = assignment
        self._database.prepare()

    @property
    def path(self) -> Path:
        return self._database.path

    # ================================================================ agents
    def for_agent(
        self, allowance: AgentAllowance, *, also: AgentAllowance | None = None
    ) -> SQLiteUsageStore:
        """This ledger, for the runs of one agent (ADR-0020, slice 4).

        A store of the same kind and not a wrapper around this one: the
        run it is handed to reserves and settles exactly as it would with
        any ledger, and nothing stands between the two.
        """
        return SQLiteUsageStore(
            self._database.path,
            busy_timeout_seconds=self._busy_timeout,
            clock=self._clock,
            allowance=allowance,
            also=also,
        )

    def for_assignment(self, allowance: AssignmentAllowance) -> SQLiteUsageStore:
        """This ledger, for the runs of one engineering assignment
        (ADR-0022, section 18). The agents it is bound to stay bound: the
        assignment's limit is one more check under the same lock, and it
        can only lower what the others admitted."""
        return SQLiteUsageStore(
            self._database.path,
            busy_timeout_seconds=self._busy_timeout,
            clock=self._clock,
            allowance=self._allowance,
            also=self._also,
            assignment=allowance,
        )

    def agent_periods(
        self, scope: Scope, allowance: AgentAllowance, *, currency: str
    ) -> tuple[PeriodStatus, ...]:
        with self._database.transaction(write=False) as connection:
            return _agent_periods(connection, scope, allowance, currency, self._clock())

    # ================================================================ runs
    def reserve(
        self,
        scope: Scope,
        *,
        execution_id: str,
        currency: str,
        max_cost: Decimal | None,
        timeout_seconds: float,
        spends_nothing: bool = False,
    ) -> Reservation:
        # Before anything is read or written: a row made from a bad value
        # could not be read back, and one unreadable row stops every run.
        _check_reservation(execution_id, currency, max_cost, timeout_seconds)
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            if connection.execute(_SQL_GET_RUN, (*key, execution_id)).fetchone() is not None:
                raise StorageError(f"execution {execution_id} is already in the usage ledger")
            budgets = _budgets(connection, scope)
            cap = (
                _admit(connection, scope, budgets, currency, max_cost, now, spends_nothing)
                if budgets
                else None
            )
            # Whose remainder the cap is (``Reservation.lowered_by``): each
            # check below can only lower it, so the last one that did is
            # the one that holds. What is the same for every run (its own
            # limit, the workspace's budget per run) is nobody's remainder.
            same_for_all = [
                amount
                for amount in (max_cost, *(b.amount for b in budgets if b.period == "run"))
                if amount is not None
            ]
            lowered_by: CapSource = ""
            whose = ""
            if cap is not None and (not same_for_all or cap < min(same_for_all)):
                lowered_by = "workspace"
            allowance = self._allowance
            if allowance is not None and allowance.limited:
                # After the workspace's check and under the same lock: the
                # agent's budget can only lower what the workspace admitted.
                before = max_cost if cap is None else cap
                cap = _admit_agent(
                    connection,
                    scope,
                    allowance,
                    currency,
                    before,
                    now,
                    spends_nothing,
                )
                if before is None or cap < before:
                    lowered_by, whose = "agent", allowance.agent_id
            also = self._also
            if also is not None and also.limited:
                # The second agent's budget, under the same lock, after the
                # first: it can only lower what the others admitted. A run
                # counted against two agents needs room in both.
                before = max_cost if cap is None else cap
                cap = _admit_agent(
                    connection,
                    scope,
                    also,
                    currency,
                    before,
                    now,
                    spends_nothing,
                )
                if before is None or cap < before:
                    lowered_by, whose = "agent", also.agent_id
            assignment = self._assignment
            if assignment is not None:
                # Last, under the same lock: what every run of the
                # assignment has reserved or was charged is compared with
                # the limit a person stored with it, and this run gets at
                # most what is left. It can only lower.
                before = max_cost if cap is None else cap
                cap, held = _admit_assignment(
                    connection,
                    scope,
                    assignment,
                    currency,
                    before,
                    spends_nothing,
                    now,
                )
                if before is None or cap < before:
                    lowered_by, whose = "assignment_held" if held else "assignment", ""
            expires = now + timedelta(seconds=timeout_seconds + RESERVATION_GRACE_SECONDS)
            connection.execute(
                _SQL_INSERT_RUN,
                (
                    *key,
                    execution_id,
                    now.isoformat(),
                    day_key(now),
                    month_key(now),
                    expires.isoformat(),
                    currency,
                    None if cap is None else _text(cap),
                    "" if allowance is None else allowance.agent_id,
                    # Recorded whether or not the second agent has a budget
                    # today: one it is given tomorrow counts this month's
                    # runs, as it does for the runs under its own name.
                    "" if also is None else also.agent_id,
                    "" if assignment is None else assignment.assignment_id,
                ),
            )
        return Reservation(
            execution_id=execution_id,
            cap=cap,
            currency=currency,
            lowered_by=lowered_by,
            agent_id=whose,
        )

    def settle(self, scope: Scope, execution_id: str, usage: RunUsage) -> RunRecord:
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=True) as connection:
            run = _get_run(connection, scope, execution_id)
            if run is None:
                raise StorageError(f"execution {execution_id} has no reservation to settle")
            if run.status == "settled":
                raise StorageError(f"execution {execution_id} was already settled")
            if usage.cost is not None:
                charged = usage.cost
            elif run.reserved is None:
                # No budget, so no reservation: only the known part can be
                # written down.
                charged = usage.known_cost
            else:
                # Unknown is never zero: the run is charged the most it was
                # allowed to spend, or the known part if that is more. A run
                # that can bound what it does not know (a lost model call
                # has a worst case) is charged that bound instead, when it
                # is the smaller of the two.
                most = run.reserved
                if usage.cost_ceiling is not None:
                    most = min(most, usage.cost_ceiling)
                charged = max(usage.known_cost, most)
            connection.execute(
                _SQL_SETTLE_RUN,
                (
                    "settled",
                    usage.state,
                    None if usage.cost is None else _text(usage.cost),
                    _text(usage.known_cost),
                    _text(charged),
                    sum(line.calls for line in usage.lines),
                    sum(line.input_tokens for line in usage.lines),
                    sum(line.output_tokens for line in usage.lines),
                    self._clock().isoformat(),
                    *key,
                    execution_id,
                ),
            )
            for line in usage.lines:
                connection.execute(
                    _SQL_INSERT_MODEL,
                    (
                        *key,
                        execution_id,
                        line.provider,
                        line.model,
                        line.calls,
                        line.input_tokens,
                        line.output_tokens,
                        line.unmetered_calls,
                        None if line.cost is None else _text(line.cost),
                        line.route,
                    ),
                )
            settled = _get_run(connection, scope, execution_id)
        if settled is None:  # pragma: no cover - it was written in this transaction
            raise StorageError(f"execution {execution_id} disappeared while it was being settled")
        return settled

    def release(self, scope: Scope, execution_id: str, *, audit: AuditEntry) -> RunRecord:
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            run = _get_run(connection, scope, execution_id)
            if run is None:
                raise StorageError(f"no run {execution_id} in the usage ledger for {scope}")
            if not run.is_estimate(now):
                if run.status == "open" and run.reserved is not None:
                    raise StorageError(
                        f"run {execution_id} may still be running: its reservation can be "
                        f"released after {run.expires_at:%Y-%m-%d %H:%M:%S} UTC"
                    )
                raise StorageError(
                    f"run {execution_id} is counted by what it cost, not by an estimate: "
                    "there is nothing to release"
                )
            connection.execute(
                _SQL_RELEASE_RUN, (_text(run.known_cost), now.isoformat(), *key, execution_id)
            )
            append_record(connection, scope, audit, now)
            released = _get_run(connection, scope, execution_id)
        if released is None:  # pragma: no cover - it was written in this transaction
            raise StorageError(f"run {execution_id} disappeared while it was being released")
        return released

    # ================================================================ budgets
    def budgets(self, scope: Scope) -> tuple[Budget, ...]:
        with self._database.transaction(write=False) as connection:
            return _budgets(connection, scope)

    def set_budget(
        self,
        scope: Scope,
        period: BudgetPeriod,
        amount: Decimal,
        currency: str,
        *,
        expected: Budget | None,
        audit: AuditEntry,
    ) -> AuditRecord:
        try:
            budget = Budget(period=period, amount=amount, currency=currency, updated_at=_now())
        except ValidationError as exc:
            raise StorageError(
                "a budget needs a period, a non-negative amount and a currency"
            ) from exc
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            _unchanged(connection, scope, budget.period, expected)
            connection.execute(
                _SQL_UPSERT_BUDGET,
                (
                    scope.user_id,
                    scope.workspace_id,
                    budget.period,
                    _text(budget.amount),
                    budget.currency,
                    now.isoformat(),
                ),
            )
            return append_record(connection, scope, audit, now)

    def clear_budget(
        self, scope: Scope, period: BudgetPeriod, *, expected: Budget, audit: AuditEntry
    ) -> AuditRecord:
        with self._database.transaction(write=True) as connection:
            if not any(budget.period == period for budget in _budgets(connection, scope)):
                raise StorageError(f"there is no {period} budget for {scope}")
            _unchanged(connection, scope, period, expected)
            connection.execute(_SQL_DELETE_BUDGET, (scope.user_id, scope.workspace_id, period))
            return append_record(connection, scope, audit, self._clock())

    # ================================================================ reading
    def status(self, scope: Scope) -> BudgetStatus:
        with self._database.transaction(write=False) as connection:
            return _status(connection, scope, self._clock())

    def report(
        self, scope: Scope, *, by: Literal["day", "model", "route"], since_day: str
    ) -> tuple[UsageRow, ...]:
        with self._database.transaction(write=False) as connection:
            return _report(connection, scope, by, since_day)


def _status(connection: Connection, scope: Scope, now: datetime) -> BudgetStatus:
    key = (scope.user_id, scope.workspace_id)
    budgets = _budgets(connection, scope)
    month = _runs(connection.execute(_SQL_RUNS_OF_MONTH, (*key, month_key(now))).fetchall())
    open_runs = _runs(connection.execute(_SQL_OPEN_RUNS, key).fetchall())
    periods = tuple(_period_status(budget, month, now) for budget in budgets)
    return BudgetStatus(
        scope=scope,
        now=now,
        periods=periods,
        open_runs=tuple(run for run, _day in open_runs),
        estimates=tuple(
            run for run, _day in month if run.status != "open" and run.is_estimate(now)
        ),
    )


def read_status(path: Path, scope: Scope, *, now: datetime) -> BudgetStatus:
    """What :meth:`SQLiteUsageStore.status` says, for a command that only
    looks: it creates no file, runs no migration and can't write.

    ``vanthor status`` and ``vanthor inbox`` read through this (ADR-0024,
    section 7). Every statement names only columns the ledger's tables have
    had since migration 6 created them, so one function serves every schema
    version. A database with no ledger has no budget and no run.
    """
    if not path.is_file():
        return BudgetStatus(scope=scope, now=now)
    database = SQLiteDatabase(path, label="usage database", read_only=True)
    with database.transaction(write=False) as connection:
        if connection.execute(_SQL_TABLE_EXISTS, ("usage_runs",)).fetchone() is None:
            return BudgetStatus(scope=scope, now=now)
        return _status(connection, scope, now)


def read_chain_use(path: Path, scope: Scope, *, since_day: str) -> tuple[ChainUse, ...]:
    """How each named chain's routes were used since ``since_day``, for a
    command that only looks: see :func:`read_report`.

    It reads the route labels of settled runs and counts. A database from
    before the column (migration 21) has no label on any line, so no chain
    is reported for it, which is true of it. The label is for reports
    (decision 26): this is one, and nothing that decides may call it.
    """
    if not path.is_file():
        return ()
    database = SQLiteDatabase(path, label="usage database", read_only=True)
    with database.transaction(write=False) as connection:
        if (
            schema_version(connection) < _ROUTE_COLUMN_VERSION
            or connection.execute(_SQL_TABLE_EXISTS, ("usage_models",)).fetchone() is None
        ):
            return ()
        rows = connection.execute(
            _SQL_ROUTE_LINES_SINCE, (scope.user_id, scope.workspace_id, since_day)
        ).fetchall()
    return _chain_use(rows)


def _chain_use(rows: list[tuple[object, ...]]) -> tuple[ChainUse, ...]:
    # chain -> run -> the routes that run has a line of, and
    # label -> [runs, calls, unmetered].
    routes_of_run: dict[str, dict[str, set[str]]] = {}
    totals: dict[str, tuple[set[str], list[int]]] = {}
    for run, label, calls, unmetered in rows:
        route = str(label)
        chain = route.split("/", 1)[0]
        routes_of_run.setdefault(chain, {}).setdefault(str(run), set()).add(route)
        runs, counts = totals.setdefault(route, (set(), [0, 0]))
        runs.add(str(run))
        try:
            counts[0] += int(str(calls))
            counts[1] += int(str(unmetered))
        except ValueError as exc:
            raise StorageError(f"the usage record of run {run} is not valid") from exc
    return tuple(
        ChainUse(
            chain=chain,
            runs=len(by_run),
            moved_on=sum(1 for used in by_run.values() if len(used) > 1),
            routes=tuple(
                RouteUse(
                    route=route,
                    runs=len(totals[route][0]),
                    calls=totals[route][1][0],
                    unmetered=totals[route][1][1],
                )
                for route in sorted({route for used in by_run.values() for route in used})
            ),
        )
        for chain, by_run in sorted(routes_of_run.items())
    )


def _report(
    connection: Connection, scope: Scope, by: Literal["day", "model", "route"], since_day: str
) -> tuple[UsageRow, ...]:
    key = (scope.user_id, scope.workspace_id, since_day)
    if by == "day":
        return _report_by_day(_runs(connection.execute(_SQL_RUNS_SINCE, key).fetchall()))
    if by == "route":
        # A database from before the column (a look at one that was not
        # migrated, :func:`read_report`): no line has a route, which is
        # true of it.
        if schema_version(connection) >= _ROUTE_COLUMN_VERSION:
            return _report_by_route(connection.execute(_SQL_ROUTES_SINCE, key).fetchall())
        return _report_by_route(connection.execute(_SQL_ROUTES_SINCE_UNLABELLED, key).fetchall())
    return _report_by_model(connection.execute(_SQL_MODELS_SINCE, key).fetchall())


def read_report(
    path: Path, scope: Scope, *, by: Literal["day", "model", "route"], since_day: str
) -> tuple[UsageRow, ...]:
    """What :meth:`SQLiteUsageStore.report` says, for a command that only
    looks: it creates no file, runs no migration and can't write.

    ``vanthor usage`` reads through this (ADR-0024, decision 29). Every
    statement of the three reports names only columns the two tables have
    had since they were created, except the route, and a database from
    before that column is asked without it. A database with no ledger has
    recorded nothing.
    """
    if not path.is_file():
        return ()
    database = SQLiteDatabase(path, label="usage database", read_only=True)
    with database.transaction(write=False) as connection:
        if connection.execute(_SQL_TABLE_EXISTS, ("usage_runs",)).fetchone() is None:
            return ()
        return _report(connection, scope, by, since_day)


def has_usage_tables(path: Path) -> bool:
    """Whether the database at ``path`` exists and has the ledger's tables.
    Changes nothing: a reader treats a missing or older database as empty."""
    if not path.is_file():
        return False
    database = SQLiteDatabase(path, label="usage database")
    with database.transaction(write=False) as connection:
        return connection.execute(_SQL_TABLE_EXISTS, ("usage_runs",)).fetchone() is not None


def read_budgets(path: Path, scope: Scope) -> tuple[Budget, ...]:
    """The scope's budgets in the database at ``path``, changing nothing.

    Creates no file and runs no migration. It is how ``vanthor run`` finds
    out whether a workspace has a budget before it touches a database that
    may not exist. A database from before budgets existed has none.
    """
    if not path.is_file():
        return ()
    database = SQLiteDatabase(path, label="usage database")
    with database.transaction(write=False) as connection:
        if connection.execute(_SQL_TABLE_EXISTS, ("workspace_budgets",)).fetchone() is None:
            return ()
        return _budgets(connection, scope)


# ---------------------------------------------------------------- admission
def _check_reservation(
    execution_id: object, currency: object, max_cost: object, timeout_seconds: object
) -> None:
    """Refuse a reservation whose values could not be stored and read back."""
    if not isinstance(execution_id, str) or not execution_id:
        raise StorageError("a reservation needs the ID of its execution")
    if not isinstance(currency, str) or re.fullmatch(CURRENCY_PATTERN, currency) is None:
        raise StorageError("a reservation needs a currency of three capital letters")
    if max_cost is not None and (
        not isinstance(max_cost, Decimal) or not max_cost.is_finite() or max_cost < 0
    ):
        # Not a float either: an amount is exact or it is not an amount.
        raise StorageError("a run's cost limit must be a finite, non-negative Decimal")
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, int | float)
        or not math.isfinite(timeout_seconds)
        or timeout_seconds < 0
    ):
        raise StorageError("a reservation needs its run's time limit in seconds")


def _unchanged(
    connection: Connection, scope: Scope, period: BudgetPeriod, expected: Budget | None
) -> None:
    """Raise unless the stored ``period`` budget is the one the caller saw.

    Called with the write lock held, so the budget can't change between this
    comparison and the write that follows it.
    """
    stored = {budget.period: budget for budget in _budgets(connection, scope)}.get(period)
    seen = None if expected is None else (expected.amount, expected.currency)
    now = None if stored is None else (stored.amount, stored.currency)
    if seen != now:
        raise StorageError(
            f"the {period} budget for {scope} was changed by another command in the "
            "meantime: nothing was written, run the command again"
        )


def _admit(
    connection: Connection,
    scope: Scope,
    budgets: tuple[Budget, ...],
    currency: str,
    max_cost: Decimal | None,
    now: datetime,
    spends_nothing: bool,
) -> Decimal:
    """The most a run that starts ``now`` may spend, or :class:`BudgetExceeded`.

    Called with the write lock held, so what is read here can't change before
    the reservation is written.
    """
    for budget in budgets:
        if budget.currency != currency:
            # Comparing amounts in two currencies would be a guess.
            raise BudgetExceeded(
                f"the {budget.period} budget for {scope} is in {budget.currency} and this "
                f"run's prices are in {currency}: nothing can be compared, so nothing is "
                "admitted"
            )
    rows = connection.execute(
        _SQL_RUNS_OF_MONTH, (scope.user_id, scope.workspace_id, month_key(now))
    ).fetchall()
    month = _runs(rows)
    caps: list[Decimal] = [] if max_cost is None else [max_cost]
    for budget in budgets:
        if budget.period == "run":
            caps.append(budget.amount)
            continue
        status = _period_status(budget, month, now)
        if status.other_currencies:
            # Not added, not converted, and not ignored: what was spent in
            # another currency is spending this budget can't measure.
            raise BudgetExceeded(
                f"the {budget.period} budget for {scope} is in {budget.currency}, and runs "
                f"of {status.key} (UTC) were counted in {', '.join(status.other_currencies)}: "
                "amounts in two currencies can't be added, so nothing is admitted until "
                f"that {budget.period} is over (or the budget is cleared)"
            )
        available = status.available
        # A budget of exactly 0 admits runs with a cap of 0: free models
        # only, as with max_cost=0 (ADR-0012). Any other budget with nothing
        # left admits nothing, or every further run could overspend it by
        # one more model call.
        if available < 0 or (available == 0 and budget.amount > 0):
            held = (
                f", {_text(status.reserved)} reserved by runs that have not finished"
                if status.reserved
                else ""
            )
            raise BudgetExceeded(
                f"the {budget.period} budget of {_text(budget.amount)} {budget.currency} for "
                f"{scope} has nothing left for {status.key} (UTC): "
                f"{_text(status.spent)} spent{held}"
            )
        caps.append(available)
    cap = min(caps)
    if cap == 0 and spends_nothing is not True:
        # A cap of 0 is only checked after a model call, and by then the
        # call is paid for: N runs at once would make N paid calls against
        # a budget of nothing. So a run that might spend is not started.
        zero = [f"the {b.period} budget" for b in budgets if b.amount == 0]
        if max_cost == 0:
            zero.append("the run's own cost limit")
        raise BudgetExceeded(
            f"{' and '.join(zero)} for {scope} is 0 {currency}, which admits only a run "
            "whose every model is priced at 0, and a model that may answer this run has a "
            "price above 0 or no price"
        )
    return cap


def read_agent_periods(
    path: Path, scope: Scope, allowance: AgentAllowance, *, currency: str, now: datetime
) -> tuple[PeriodStatus, ...]:
    """What :meth:`SQLiteUsageStore.agent_periods` says, for a command that
    only looks: it creates no file and runs no migration.

    A database from before a ledger row named its agent has attributed
    nothing to any agent, so every budget is shown untouched. That is what
    the reservation will find too: it counts from the first run after the
    upgrade.
    """
    if not path.is_file():
        return _untouched(allowance, currency, now)
    database = SQLiteDatabase(path, label="usage database", read_only=True)
    with database.transaction(write=False) as connection:
        version = schema_version(connection)
        if (
            version < _AGENT_COLUMN_VERSION
            or connection.execute(_SQL_TABLE_EXISTS, ("usage_runs",)).fetchone() is None
        ):
            return _untouched(allowance, currency, now)
        # A database from before a row could name a second agent has no run
        # that was counted against two: the statement of before is the
        # whole truth about it.
        return _agent_periods(
            connection, scope, allowance, currency, now, also=version >= _ALSO_COLUMN_VERSION
        )


def _agent_budgets(allowance: AgentAllowance, currency: str, now: datetime) -> list[Budget]:
    """The agent's budgets as the ledger's own kind of budget, in the
    currency of the run they are asked about."""
    return [
        Budget(period=period, amount=amount, currency=currency, updated_at=now)
        for period in AGENT_PERIODS
        if (amount := allowance.amount(period)) is not None
    ]


def _untouched(allowance: AgentAllowance, currency: str, now: datetime) -> tuple[PeriodStatus, ...]:
    return tuple(
        _period_status(budget, [], now) for budget in _agent_budgets(allowance, currency, now)
    )


def _agent_periods(
    connection: Connection,
    scope: Scope,
    allowance: AgentAllowance,
    currency: str,
    now: datetime,
    *,
    also: bool = True,
) -> tuple[PeriodStatus, ...]:
    """``also``: whether the database has the column for a second agent (it
    has for every store that writes: only a look can be at a version
    before)."""
    budgets = _agent_budgets(allowance, currency, now)
    if not budgets:
        return ()
    key = (scope.user_id, scope.workspace_id)
    rows = (
        connection.execute(
            _SQL_AGENT_RUNS_OF_MONTH,
            (*key, allowance.agent_id, month_key(now), *key, allowance.agent_id, month_key(now)),
        ).fetchall()
        if also
        else connection.execute(
            _SQL_AGENT_RUNS_OF_MONTH_BEFORE_12, (*key, allowance.agent_id, month_key(now))
        ).fetchall()
    )
    month = _runs(rows)
    return tuple(_period_status(budget, month, now) for budget in budgets)


def _admit_agent(
    connection: Connection,
    scope: Scope,
    allowance: AgentAllowance,
    currency: str,
    cap: Decimal | None,
    now: datetime,
    spends_nothing: bool,
) -> Decimal:
    """The most a run of this agent that starts ``now`` may spend, or
    :class:`AgentBudgetExceeded`. ``cap`` is what the run's own limit and
    the workspace's budgets left it (None: neither says anything).

    The same rules as :func:`_admit`, for the same reasons, over the runs
    that carry the agent's name. Called with the write lock held.
    """
    who = f"agent {allowance.agent_id} of {scope}"
    caps: list[Decimal] = [] if cap is None else [cap]
    for status in _agent_periods(connection, scope, allowance, currency, now):
        if status.other_currencies:
            raise AgentBudgetExceeded(
                f"the {status.period} budget of {who} is counted in {currency}, and its runs "
                f"of {status.key} (UTC) were counted in {', '.join(status.other_currencies)}: "
                "amounts in two currencies can't be added, so nothing is admitted until "
                f"that {status.period} is over (or the agent's budget is removed)",
                agent_id=allowance.agent_id,
            )
        available = status.available
        if available < 0 or (available == 0 and status.amount > 0):
            held = (
                f", {_text(status.reserved)} reserved by runs that have not finished"
                if status.reserved
                else ""
            )
            raise AgentBudgetExceeded(
                f"the {status.period} budget of {_text(status.amount)} {currency} of {who} "
                f"has nothing left for {status.key} (UTC): {_text(status.spent)} spent{held}",
                agent_id=allowance.agent_id,
            )
        caps.append(available)
    admitted = min(caps)
    if admitted == 0 and spends_nothing is not True:
        raise AgentBudgetExceeded(
            f"{who} may spend 0 {currency}, which admits only a run whose every model is "
            "priced at 0, and a model that may answer this run has a price above 0 or no "
            "price",
            agent_id=allowance.agent_id,
        )
    return admitted


def assignment_usage(
    connection: Connection, scope: Scope, assignment_id: str, now: datetime
) -> AssignmentUsage:
    """What the runs of one assignment take out of its cost limit at
    ``now``: what settled runs were charged, and what runs that are taken
    to be alive hold as a reservation (:class:`AssignmentUsage`). A
    reservation past its expiry is counted in neither: it does not hold an
    assignment's limit for ever (ADR-0022, 18.12, M1). Amounts in two
    currencies are never added, so there is one sum per currency.

    For a caller that holds a connection to a database that has the column
    (every store that writes). Raises :class:`StorageError` for a row that
    can't be read."""
    rows = connection.execute(
        _SQL_ASSIGNMENT_RUNS, (scope.user_id, scope.workspace_id, assignment_id)
    ).fetchall()
    charged: dict[str, Decimal] = {}
    held: dict[str, Decimal] = {}
    for run, _day in _runs(rows):
        if run.status == "open":
            if run.reserved and run.expires_at > now:
                held[run.currency] = held.get(run.currency, _ZERO) + run.reserved
        elif run.charged:
            charged[run.currency] = charged.get(run.currency, _ZERO) + run.charged
    return AssignmentUsage(charged=charged, held=held)


def assignment_charged(
    connection: Connection, scope: Scope, assignment_id: str
) -> dict[str, Decimal]:
    """What the settled runs of one assignment were charged, per currency:
    the sum that can reach its limit. No clock is asked: time changes
    nothing of it."""
    rows = connection.execute(
        _SQL_ASSIGNMENT_RUNS, (scope.user_id, scope.workspace_id, assignment_id)
    ).fetchall()
    charged: dict[str, Decimal] = {}
    for run, _day in _runs(rows):
        if run.status != "open" and run.charged:
            charged[run.currency] = charged.get(run.currency, _ZERO) + run.charged
    return charged


def limit_reached(limit: Decimal, charged: dict[str, Decimal]) -> bool:
    """Whether an assignment whose settled runs were charged ``charged``
    has nothing left of ``limit``: the line at which the reservation
    refuses for good. Only settled charges are handed in: a reservation
    reaches nothing. A limit of exactly 0 is never "reached" by this look:
    it admits a run that can spend nothing, and the reservation refuses
    every other."""
    return limit > 0 and any(amount >= limit for amount in charged.values())


def read_assignment_usage(
    path: Path, scope: Scope, assignment_id: str, now: datetime
) -> AssignmentUsage:
    """:func:`assignment_usage` for a command that only looks: it creates
    no file and runs no migration. A database from before a ledger row
    named an assignment has counted nothing for any, which is true of it:
    no limit was enforced then."""
    if not path.is_file():
        return AssignmentUsage()
    database = SQLiteDatabase(path, label="usage database", read_only=True)
    with database.transaction(write=False) as connection:
        if (
            schema_version(connection) < _ASSIGNMENT_COLUMN_VERSION
            or connection.execute(_SQL_TABLE_EXISTS, ("usage_runs",)).fetchone() is None
        ):
            return AssignmentUsage()
        return assignment_usage(connection, scope, assignment_id, now)


def _admit_assignment(
    connection: Connection,
    scope: Scope,
    allowance: AssignmentAllowance,
    currency: str,
    cap: Decimal | None,
    spends_nothing: bool,
    now: datetime,
) -> tuple[Decimal, bool]:
    """The most a run that is a stage of this assignment may spend, or a
    refusal. ``cap`` is what the run's own limit, the workspace's budgets
    and the agents' budgets left it (None: none of them says anything).
    With it, whether another run of the assignment that has not ended holds
    part of what is left: what this run is admitted with can then grow back
    when that one settles, and can't otherwise.

    Two refusals, which mean different things:

    * :class:`AssignmentBudgetExceeded`: what settled runs were charged is
      the limit or more. That does not pass: the assignment fails.
    * :class:`AssignmentBudgetHeld`: the limit is not reached, and a run
      that is taken to be alive holds what is left. That passes (it
      settles, or its reservation expires), so the task waits.

    The rules of :func:`_admit_agent` otherwise, over the runs that carry
    the assignment's ID, with no period. Called with the write lock held,
    so two runs of one assignment can't both take the last of it."""
    what = f"the cost limit of {allowance.limit} {currency} of assignment {allowance.assignment_id}"
    usage = assignment_usage(connection, scope, allowance.assignment_id, now)
    others = sorted(name for name in usage.taken() if name != currency)
    if others:
        raise AssignmentBudgetExceeded(
            f"{what} is counted in {currency}, and runs of the assignment were counted in "
            f"{', '.join(others)}: amounts in two currencies can't be added, so nothing more "
            "of it is admitted"
        )
    charged = usage.charged.get(currency, _ZERO)
    held = usage.held.get(currency, _ZERO)
    left = allowance.limit - charged
    if left < 0 or (left == 0 and allowance.limit > 0):
        raise AssignmentBudgetExceeded(
            f"{what} is reached: {_text(charged)} {currency} is spent by its runs. Nothing "
            "more of it runs"
        )
    available = left - held
    if held > 0 and available <= 0:
        raise AssignmentBudgetHeld(
            f"{what} is not reached ({_text(charged)} {currency} is spent), and a run of the "
            f"assignment that has not ended holds the rest as its reservation ({_text(held)} "
            f"{currency}): this run waits until that one is settled or its reservation expires"
        )
    admitted = available if cap is None else min(cap, available)
    if admitted == 0 and spends_nothing is not True:
        raise AssignmentBudgetExceeded(
            f"{what} admits only a run whose every model is priced at 0, and a model that "
            "may answer this run has a price above 0 or no price"
        )
    return admitted, held > 0


def _period_status(
    budget: Budget, month: list[tuple[RunRecord, str]], now: datetime
) -> PeriodStatus:
    if budget.period == "run":
        return PeriodStatus(period="run", key="", amount=budget.amount, currency=budget.currency)
    today = day_key(now)
    key = today if budget.period == "day" else month_key(now)
    spent = reserved = _ZERO
    others: set[str] = set()
    for run, day in month:
        if budget.period == "day" and day != today:
            continue
        counted = run.counted()
        if run.currency != budget.currency:
            # Never added to an amount in the budget's currency. A run that
            # counts for nothing says nothing in any currency.
            if counted:
                others.add(run.currency)
        elif run.status == "open":
            reserved += counted
        else:
            spent += counted
    return PeriodStatus(
        period=budget.period,
        key=key,
        amount=budget.amount,
        currency=budget.currency,
        spent=spent,
        reserved=reserved,
        other_currencies=tuple(sorted(others)),
    )


# ---------------------------------------------------------------- rows
def _budgets(connection: Connection, scope: Scope) -> tuple[Budget, ...]:
    rows = connection.execute(_SQL_GET_BUDGETS, (scope.user_id, scope.workspace_id)).fetchall()
    found: dict[str, Budget] = {}
    for period, amount, currency, updated_at in rows:
        try:
            found[str(period)] = Budget(
                period=period,
                amount=_amount(amount, f"the {period} budget for {scope}"),
                currency=str(currency),
                updated_at=datetime.fromisoformat(str(updated_at)),
            )
        except (ValidationError, ValueError) as exc:
            # Never "no budget": that would lift a limit because a row is bad.
            raise StorageError(f"a stored budget for {scope} is not valid") from exc
    return tuple(found[period] for period in BUDGET_PERIODS if period in found)


def _get_run(connection: Connection, scope: Scope, execution_id: str) -> RunRecord | None:
    row = connection.execute(
        _SQL_GET_RUN, (scope.user_id, scope.workspace_id, execution_id)
    ).fetchone()
    return None if row is None else _run(row)[0]


def _runs(rows: list[tuple[object, ...]]) -> list[tuple[RunRecord, str]]:
    return [_run(row) for row in rows]


def _run(row: tuple[object, ...]) -> tuple[RunRecord, str]:
    """One ledger row and the UTC day it is counted in."""
    (
        execution_id,
        started_at,
        finished_at,
        status,
        state,
        currency,
        reserved,
        expires_at,
        cost,
        known_cost,
        charged,
        model_calls,
        input_tokens,
        output_tokens,
        day,
    ) = row
    where = f"the usage record of run {execution_id}"
    try:
        record = RunRecord(
            execution_id=str(execution_id),
            started_at=datetime.fromisoformat(str(started_at)),
            finished_at=None if finished_at is None else datetime.fromisoformat(str(finished_at)),
            status=status,  # type: ignore[arg-type]  # validated by the model
            state=str(state),
            currency=str(currency),
            reserved=_optional(reserved, where),
            expires_at=datetime.fromisoformat(str(expires_at)),
            cost=_optional(cost, where),
            known_cost=_amount(known_cost, where),
            charged=_amount(charged, where),
            model_calls=model_calls,  # type: ignore[arg-type]  # validated by the model
            input_tokens=input_tokens,  # type: ignore[arg-type]
            output_tokens=output_tokens,  # type: ignore[arg-type]
        )
    except (ValidationError, ValueError) as exc:
        raise StorageError(f"{where} is not a valid stored record") from exc
    return record, str(day)


# ---------------------------------------------------------------- reports
@dataclass
class _Total:
    runs: set[str] = field(default_factory=set)
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    known_cost: Decimal = _ZERO
    unknown: int = 0


def _report_by_day(runs: list[tuple[RunRecord, str]]) -> tuple[UsageRow, ...]:
    totals: dict[tuple[str, str, str, str], _Total] = {}
    for run, day in runs:
        if run.status == "open":
            continue  # nothing is known about it yet
        total = totals.setdefault((day, "", "", run.currency), _Total())
        total.runs.add(run.execution_id)
        total.calls += run.model_calls
        total.input_tokens += run.input_tokens
        total.output_tokens += run.output_tokens
        total.known_cost += run.known_cost
        total.unknown += 1 if run.cost is None else 0
    return _rows(totals)


def _report_by_model(rows: list[tuple[object, ...]]) -> tuple[UsageRow, ...]:
    totals: dict[tuple[str, str, str, str], _Total] = {}
    for day, currency, provider, model, calls, input_tokens, output_tokens, cost, run in rows:
        total = totals.setdefault((str(day), str(provider), str(model), str(currency)), _Total())
        known = _optional(cost, f"the usage record of run {run}")
        try:
            total.calls += int(str(calls))
            total.input_tokens += int(str(input_tokens))
            total.output_tokens += int(str(output_tokens))
        except ValueError as exc:
            raise StorageError(f"the usage record of run {run} is not valid") from exc
        total.runs.add(str(run))
        total.known_cost += known if known is not None else _ZERO
        total.unknown += 1 if known is None else 0
    return _rows(totals)


def _report_by_route(rows: list[tuple[object, ...]]) -> tuple[UsageRow, ...]:
    """One row per day, route and currency. Lines no chain made are one row
    with an empty route, so the rows of a day add up to the day."""
    totals: dict[tuple[str, str, str], _Total] = {}
    for day, currency, route, calls, input_tokens, output_tokens, cost, run in rows:
        total = totals.setdefault((str(day), str(route), str(currency)), _Total())
        known = _optional(cost, f"the usage record of run {run}")
        try:
            total.calls += int(str(calls))
            total.input_tokens += int(str(input_tokens))
            total.output_tokens += int(str(output_tokens))
        except ValueError as exc:
            raise StorageError(f"the usage record of run {run} is not valid") from exc
        total.runs.add(str(run))
        total.known_cost += known if known is not None else _ZERO
        total.unknown += 1 if known is None else 0
    return tuple(
        UsageRow(
            day=day,
            route=route,
            currency=currency,
            runs=len(total.runs),
            calls=total.calls,
            input_tokens=total.input_tokens,
            output_tokens=total.output_tokens,
            known_cost=total.known_cost,
            unknown=total.unknown,
        )
        for (day, route, currency), total in sorted(totals.items())
    )


def _rows(totals: dict[tuple[str, str, str, str], _Total]) -> tuple[UsageRow, ...]:
    return tuple(
        UsageRow(
            day=day,
            provider=provider,
            model=model,
            currency=currency,
            runs=len(total.runs),
            calls=total.calls,
            input_tokens=total.input_tokens,
            output_tokens=total.output_tokens,
            known_cost=total.known_cost,
            unknown=total.unknown,
        )
        for (day, provider, model, currency), total in sorted(totals.items())
    )


class ModelUse(BaseModel):
    """One model a run called, from the ledger: a line of ``vanthor report``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: str
    model: str
    calls: int = Field(ge=0)
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)


_SQL_EXECUTION_MODELS = (
    "SELECT provider, model, calls, input_tokens, output_tokens FROM usage_models "
    "WHERE user_id = ? AND workspace_id = ? AND execution_id = ? ORDER BY provider, model"
)


def read_execution_models(
    path: Path, scope: Scope, execution_ids: Sequence[str]
) -> dict[str, tuple[ModelUse, ...]]:
    """Which models each of ``execution_ids`` called, for a command that
    only looks (``vanthor report``): it creates no file and runs no
    migration. Every column named has been in the table since it was
    created. A run the ledger does not know has no entry: a run with no
    workspace budget and no price table is recorded nowhere but in its own
    row."""
    if not path.is_file() or not execution_ids:
        return {}
    database = SQLiteDatabase(path, label="usage database", read_only=True)
    found: dict[str, tuple[ModelUse, ...]] = {}
    with database.transaction(write=False) as connection:
        if connection.execute(_SQL_TABLE_EXISTS, ("usage_models",)).fetchone() is None:
            return {}
        for execution_id in execution_ids:
            rows = connection.execute(
                _SQL_EXECUTION_MODELS, (scope.user_id, scope.workspace_id, execution_id)
            ).fetchall()
            try:
                uses = tuple(
                    ModelUse(
                        provider=str(row[0]),
                        model=str(row[1]),
                        calls=row[2],
                        input_tokens=row[3],
                        output_tokens=row[4],
                    )
                    for row in rows
                )
            except ValidationError as exc:
                raise StorageError("a stored usage line can't be read") from exc
            if uses:
                found[execution_id] = uses
    return found
