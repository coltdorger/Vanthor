"""The spending ledger interface: budgets, reservations and usage (ADR-0018, slice 2).

A run's limits (``ExecutionLimits``, ADR-0012) bound one run. This module is
about what several runs spend together: a workspace's budget for a day and
for a month, and the record of what each run used. It says *what* a ledger
does and has no SQL in it. The SQLite adapter is
:mod:`vanthor.memory.sqlite_usage`.

**Reserve, then settle.** Checking "is there budget left?" and then running
is a race: two runs that start together both see the same remainder and both
spend it. So a run does not look at the remainder, it takes part of it:

1. Before the first model call the run *reserves* the most it may spend: the
   smallest of its own ``max_cost``, the workspace's per-run budget, and what
   is left of the day's and the month's budget. The reservation is written
   under the database's write lock, and it counts against the budget from
   that moment, exactly as if it had been spent.
2. That amount becomes the run's ``max_cost``, which the runtime already
   enforces after every model response.
3. When the run ends, however it ends, it *settles*: the reservation is
   replaced by what the run actually cost.

Runs that are admitted at the same time therefore hold reservations that add
up to no more than the budget, and each is held to its own. What a budget can
still be passed by is what ``max_cost`` can be passed by: the one model call
that crosses the line, because a call's cost is known only when it is over.

**Unknown is never zero** (ADR-0012), here too:

* A run whose cost can't be computed is charged what it reserved, the most
  it was allowed to spend, not the part that happens to be known. The one
  exception is a run that can say what it cost *at most*
  (``RunUsage.cost_ceiling``): a model call that was lost has a worst case,
  and that is charged instead when it is less than the reservation.
* A reservation that was never settled (the process was killed) keeps
  counting in full.
* A budget in another currency than the run's price table admits nothing,
  and neither does a period that already holds spending in another currency
  than its budget: amounts in two currencies are never added.
* A limit of exactly 0 admits only a run that says it can spend nothing
  (every model that may answer it is priced at 0). "The cost is checked
  after the call" would let each of N runs make one paid call first.

Both of the first two are estimates in the cautious direction, and a person
can replace one by the known amount (:meth:`SpendingLedger.release`).

**A day is a UTC day.** Every period key is computed from a UTC timestamp, so
"today" is the same day for every process that shares the database, whatever
its time zone setting, and it never has 23 or 25 hours.

Amounts are :class:`~decimal.Decimal` here and text in storage. They are
never floats.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from vanthor.memory.audit import AuditEntry, AuditRecord
from vanthor.memory.store import IDENTIFIER_PATTERN, Scope

# What a budget is for. ``run`` caps every single run of the workspace (and
# so the size of its reservation), ``day`` and ``month`` cap what all runs
# that started in that UTC day or month spend together.
BudgetPeriod = Literal["run", "day", "month"]
BUDGET_PERIODS: tuple[BudgetPeriod, ...] = ("run", "day", "month")
CURRENCY_PATTERN = r"^[A-Z]{3}$"
MAX_NAME_CHARS = 128
# How long after its run's time limit a reservation is still taken to belong
# to a living run. After that it is "abandoned": it still counts, and a
# person may release it.
RESERVATION_GRACE_SECONDS = 60.0

# A run's row in the ledger. ``open``: reserved (or just started, when there
# is no budget) and not settled yet. ``settled``: the run reported what it
# used. ``released``: a person replaced an estimated charge by the known one.
RunStatus = Literal["open", "settled", "released"]
# Whose remainder a reservation's cap is (``Reservation.lowered_by``).
CapSource = Literal["", "workspace", "agent", "assignment", "assignment_held"]

Amount = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]
# The periods an agent can have a budget of its own for. Not ``run``: an
# agent's limit per run is its ``max_cost``.
AGENT_PERIODS: tuple[BudgetPeriod, ...] = ("day", "month")


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class AgentAllowance(_Frozen):
    """Which agent a run is a run of, and what that agent may spend
    (ADR-0020, slice 4).

    The amounts are in the currency of the run's price table, like a run's
    ``max_cost``. None means the agent has no budget for that period. Its
    runs are recorded under its name whenever the ledger is open for them
    (the workspace has a budget, or usage is recorded), and only then: a
    budget set later counts what was spent before only if the ledger was
    open at the time. Otherwise it counts from the first run after it.
    """

    agent_id: str = Field(pattern=IDENTIFIER_PATTERN)
    day: Amount | None = None
    month: Amount | None = None

    @property
    def limited(self) -> bool:
        return self.day is not None or self.month is not None

    def amount(self, period: BudgetPeriod) -> Decimal | None:
        return {"day": self.day, "month": self.month}.get(period)


class AssignmentAllowance(_Frozen):
    """Which engineering assignment a run is a stage of, and what all runs
    of that assignment may cost together (ADR-0022, section 18).

    ``limit`` is in the currency of the run's price table, like an agent's
    budget. It has no period: it counts every run that ever carried the
    assignment's ID and was settled, whatever day it started, and the
    reservation of a run that is still taken to be alive.
    """

    assignment_id: str = Field(pattern=r"^fa_[0-9a-f]{12}$")
    limit: Amount


class AssignmentUsage(_Frozen):
    """What the runs of one assignment take out of its cost limit, per
    currency, in two sums that mean different things (ADR-0022, 18.12, M1).

    ``charged`` is what settled runs were charged: money that is spent (or,
    where a cost is unknown, an estimate in the cautious direction). Only
    this can *reach* a limit, and only this fails an assignment.

    ``held`` is what runs that have not settled reserved, while their
    reservation has not expired: an upper bound of a run that is taken to
    be alive. It keeps another run from starting, and fails nothing. A
    reservation past its expiry is in neither sum: a stage has one task
    and one lease at a time, so the run it belonged to is over, and what
    it spent is not known (``vanthor budget release`` and the workspace's
    and the agents' budgets still count it, in the cautious direction).
    """

    charged: dict[str, Decimal] = Field(default_factory=dict)
    held: dict[str, Decimal] = Field(default_factory=dict)

    def taken(self) -> dict[str, Decimal]:
        """Both sums together: what a new run can't have."""
        both = dict(self.charged)
        for currency, amount in self.held.items():
            both[currency] = both.get(currency, Decimal(0)) + amount
        return both


def day_key(moment: datetime) -> str:
    """The UTC day ``moment`` falls in, as ``YYYY-MM-DD``."""
    return moment.astimezone(UTC).strftime("%Y-%m-%d")


def month_key(moment: datetime) -> str:
    """The UTC month ``moment`` falls in, as ``YYYY-MM``."""
    return moment.astimezone(UTC).strftime("%Y-%m")


class Budget(_Frozen):
    """One spending limit of one workspace."""

    period: BudgetPeriod
    amount: Amount
    currency: str = Field(pattern=CURRENCY_PATTERN)
    updated_at: datetime


class UsageLine(_Frozen):
    """What one provider and model used in one run."""

    provider: str = Field(max_length=MAX_NAME_CHARS)
    model: str = Field(max_length=MAX_NAME_CHARS)
    calls: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    unmetered_calls: int = Field(default=0, ge=0)
    # None when it can't be computed (no price, or token counts missing).
    cost: Amount | None = None
    # The route of a named chain these calls went to (``chat/fast``), or ""
    # for a provider that was called directly (ADR-0024, section 13.4). A
    # label for reports: no budget and no decision reads it.
    route: str = Field(default="", max_length=MAX_NAME_CHARS)


class RunUsage(_Frozen):
    """What a run reports when it ends."""

    # The execution's terminal state (``completed``, ``cancelled``, ...).
    state: str = Field(pattern=r"^[a-z_]{1,32}$")
    currency: str = Field(pattern=CURRENCY_PATTERN)
    # None unless the cost of every model that answered is known.
    cost: Amount | None
    # The part that is known: a lower bound.
    known_cost: Amount
    # When ``cost`` is None: the most the run can have cost, if the run can
    # say. None means "no idea", and the whole reservation is charged.
    cost_ceiling: Amount | None = None
    lines: tuple[UsageLine, ...] = ()


class Reservation(_Frozen):
    """What a run was admitted with."""

    execution_id: str
    # The most the run may spend, to be enforced as its ``max_cost``. None
    # when the workspace has no budget: the run is recorded and not limited
    # by the ledger.
    cap: Amount | None
    currency: str
    # Whose remainder the cap is, when a budget lowered it below what holds
    # for every run alike (the run's own limit, the workspace's budget per
    # run). "workspace": what a day's or a month's budget had left.
    # "agent": what the budget of ``agent_id`` had left. "assignment": what
    # the cost limit of the run's engineering assignment had left, and
    # "assignment_held" when part of that is held by another of its runs
    # that has not ended. "" when no budget lowered it.
    #
    # The runtime reads it at one moment: when the cap turns out to be less
    # than the first model call of the run can cost (B10). A remainder
    # grows back (the day ends, a reservation settles), so that run is "not
    # admitted", with the code the ledger's own refusal would have had, and
    # a limit that is the same for every run is not.
    lowered_by: CapSource = ""
    agent_id: str = ""


class RunRecord(_Frozen):
    """One run in the ledger."""

    execution_id: str
    started_at: datetime
    finished_at: datetime | None
    status: RunStatus
    # The execution's terminal state, or "" while the run is open.
    state: str
    currency: str
    reserved: Amount | None
    # Until when the reservation is taken to belong to a living run.
    expires_at: datetime
    cost: Amount | None
    known_cost: Amount
    # What counts against the budgets: the cost, or an estimate in the
    # cautious direction when the cost is unknown.
    charged: Amount
    model_calls: int = Field(ge=0)
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)

    def counted(self) -> Decimal:
        """What this run takes out of a budget right now."""
        if self.status == "open":
            return self.reserved if self.reserved is not None else Decimal(0)
        return self.charged

    def is_estimate(self, now: datetime) -> bool:
        """Whether what is counted is an estimate a person may release:
        a reservation whose run is taken to be dead, or a settled run of
        unknown cost that was charged more than is known."""
        if self.status == "open":
            return self.reserved is not None and self.expires_at <= now
        return self.status == "settled" and self.cost is None and self.charged > self.known_cost


class PeriodStatus(_Frozen):
    """One budget, and what has been taken out of it."""

    period: BudgetPeriod
    # The day or month the figures are for (``2026-11-26``), or "" for ``run``.
    key: str
    amount: Amount
    currency: str
    # Settled and released runs.
    spent: Amount = Decimal(0)
    # Reservations of runs that have not settled.
    reserved: Amount = Decimal(0)
    # Currencies other than the budget's that runs of this period were
    # counted in. Their amounts are in neither sum, and while there are any
    # the period admits nothing.
    other_currencies: tuple[str, ...] = ()

    @property
    def available(self) -> Decimal:
        """What is left. Negative after a run passed the budget on its last call."""
        return self.amount - self.spent - self.reserved


class BudgetStatus(_Frozen):
    scope: Scope
    now: datetime
    periods: tuple[PeriodStatus, ...] = ()
    # Runs that have not settled, and settled runs counted by an estimate.
    open_runs: tuple[RunRecord, ...] = ()
    estimates: tuple[RunRecord, ...] = ()


class UsageRow(_Frozen):
    """One line of a usage report: a day, a day and a model, or a day and
    a route."""

    day: str
    provider: str = ""
    model: str = ""
    # Only in a report by route: the label, or "" for calls no chain made.
    route: str = ""
    runs: int = Field(default=0, ge=0)
    calls: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    # The known part of the cost, per currency: a report never adds two
    # currencies together.
    currency: str = ""
    known_cost: Amount = Decimal(0)
    # How many of the runs (or of the model's entries) have an unknown cost.
    # When it is not 0, ``known_cost`` is a lower bound.
    unknown: int = Field(default=0, ge=0)


class RouteUse(_Frozen):
    """What one route of a named chain was asked, over the days of a look."""

    # The label a usage line carries: the chain and the route (``chat/fast``).
    route: str
    runs: int = Field(default=0, ge=0)
    calls: int = Field(default=0, ge=0)
    # Calls whose usage was never reported: a host that did not answer, a
    # connection that closed. They are in ``calls`` too.
    unmetered: int = Field(default=0, ge=0)


class ChainUse(_Frozen):
    """How a named chain's routes were used (ADR-0024, sections 7 and 13.4):
    the "routes used" count ``vanthor status`` shows.

    The ledger has one line per run and model, so this counts **runs**: a
    run with lines of two routes of one chain moved on at least once. It
    can't say how many calls of that run did.
    """

    chain: str
    # Runs with at least one line of this chain.
    runs: int = Field(default=0, ge=0)
    # Of those, runs with lines of more than one of its routes.
    moved_on: int = Field(default=0, ge=0)
    routes: tuple[RouteUse, ...] = ()


@runtime_checkable
class SpendingLedger(Protocol):
    """What a run needs from the ledger: admission and settlement. Nothing
    here changes a budget.

    Both methods raise :class:`~vanthor.core.errors.StorageError` when the
    storage fails.
    """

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
        """Admit a run and reserve what it may spend, in one transaction.

        ``spends_nothing`` is the caller's statement that every model that
        may answer this run is priced at 0. Only such a run is admitted when
        what it may spend is exactly 0.

        Raises :class:`~vanthor.core.errors.BudgetExceeded` when a budget has
        nothing left, is in another currency than ``currency``, or allows 0
        and the run might spend something.
        """
        ...

    def settle(self, scope: Scope, execution_id: str, usage: RunUsage) -> RunRecord:
        """Replace the run's reservation by what it used."""
        ...


@runtime_checkable
class AgentSpending(Protocol):
    """What the worker needs from a ledger for a registered agent's runs.

    Neither method changes a budget: an agent's budget is part of the
    agent, and is changed where an agent is changed.
    """

    def for_agent(
        self, allowance: AgentAllowance, *, also: AgentAllowance | None = None
    ) -> SpendingLedger:
        """This ledger, for the runs of one agent: every run it admits is
        recorded under the agent's name and is admitted only if the agent's
        own budgets have room too, in the same transaction as the
        workspace's check. A refusal for the agent's budget is an
        :class:`~vanthor.core.errors.AgentBudgetExceeded`.

        ``also`` is a second agent the same runs are counted against
        (ADR-0021, section 15.4): for delegated work ``allowance`` is the
        agent that pays and ``also`` the agent that runs it. A run is
        admitted only if **both** have room, gets the smallest of what
        they leave, and its one row carries both names. A second agent can
        only narrow."""
        ...

    def agent_periods(
        self, scope: Scope, allowance: AgentAllowance, *, currency: str
    ) -> tuple[PeriodStatus, ...]:
        """The agent's budgets and what its runs have taken out of them so
        far today and this month (UTC). Changes nothing. A look: what
        decides is the reservation."""
        ...


@runtime_checkable
class AssignmentSpending(Protocol):
    """What the worker's helper for an assignment's stage needs from a
    ledger (ADR-0022, section 18). It changes no budget and no limit: the
    limit is part of the assignment, written by a person's command."""

    def for_assignment(self, allowance: AssignmentAllowance) -> SpendingLedger:
        """This ledger, as it is (the agents it is bound to stay bound),
        for the runs of one assignment: every run it admits carries the
        assignment's ID and is admitted only if the assignment's limit has
        room too, in the same transaction as every other check. A refusal
        for that limit is an
        :class:`~vanthor.core.errors.AssignmentBudgetExceeded`. It can only
        narrow what a run may spend."""
        ...


@runtime_checkable
class BudgetStore(Protocol):
    """What a person's commands need: budgets, their state, and reports.

    A budget change and the audit record that explains it are one write.
    """

    def budgets(self, scope: Scope) -> tuple[Budget, ...]: ...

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
        """Set one budget, if it is still what the caller saw.

        ``expected`` is the budget the caller read before deciding (None:
        there was none). It is compared with what is stored inside the
        transaction that writes. If they differ nothing is written and a
        ``StorageError`` says so: the question a person answered, and the
        ``from`` in the audit record, were about a budget that is gone.
        """
        ...

    def clear_budget(
        self, scope: Scope, period: BudgetPeriod, *, expected: Budget, audit: AuditEntry
    ) -> AuditRecord:
        """Remove one budget, if it is still ``expected``. Raises
        ``StorageError`` if there is none or it has changed."""
        ...

    def release(self, scope: Scope, execution_id: str, *, audit: AuditEntry) -> RunRecord:
        """Count a run by its known cost instead of an estimate.

        Only for a run whose counted amount *is* an estimate
        (:meth:`RunRecord.is_estimate`). Anything else is a ``StorageError``.
        """
        ...

    def status(self, scope: Scope) -> BudgetStatus: ...

    def report(
        self, scope: Scope, *, by: Literal["day", "model", "route"], since_day: str
    ) -> tuple[UsageRow, ...]:
        """Usage of the runs that started on or after ``since_day`` (UTC)."""
        ...
