"""``vanthor budget`` and ``vanthor usage``: spending limits across runs (ADR-0018, slice 2).

``VANTHOR_MAX_COST`` bounds one run. A budget bounds a workspace: what all
its runs may spend in a UTC day and in a UTC month, and optionally what any
single run may reserve. Budgets are stored in the database, per user and
workspace like everything else, and enforced by every ``vanthor run`` there
(see :mod:`vanthor.memory.usage` for how: reserve, then settle).

Who can change a budget: a person, with these commands. A run is handed the
ledger as something to reserve from and settle to, and nothing else. No tool
reads or changes a budget, and model output is never an argument here.

A change that lets the workspace spend *more* is confirmed first: setting a
budget, raising one, clearing one, and releasing an estimated charge. On a
terminal the answer is typed. Without one the command refuses unless ``--yes``
is given. Lowering a budget is not asked about. Every change is written to
the audit log in the same transaction as the change itself.

**A day is a UTC day**, and a month a UTC month. ``budget show`` says when
each resets.

``vanthor usage`` reports what was recorded: per day, or per day and model.
Runs are recorded when the workspace has a budget, or always with
``VANTHOR_RECORD_USAGE=true``. An amount in a report is the *known* part of
the cost. Where some cost is unknown the report says so instead of showing a
total that looks complete.

Nothing here creates a database except ``budget set``.
"""

from __future__ import annotations

import argparse
import json
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TextIO, get_args

from vanthor.cli import security
from vanthor.cli.approval import confirm
from vanthor.config.settings import Settings
from vanthor.core.errors import ConfigurationError, StorageError
from vanthor.gateway.accounting import PriceTable, format_money
from vanthor.gateway.factory import DEFAULT_MOCK_MODEL
from vanthor.gateway.routing import chain_of
from vanthor.memory import Scope
from vanthor.memory.audit import BUDGET_CHANGED, BUDGET_RELEASED, AuditEntry
from vanthor.memory.sqlite_usage import (
    SQLiteUsageStore,
    has_usage_tables,
    read_budgets,
    read_report,
)
from vanthor.memory.store import IDENTIFIER_PATTERN
from vanthor.memory.usage import (
    Budget,
    BudgetPeriod,
    BudgetStatus,
    PeriodStatus,
    RunRecord,
    UsageRow,
    day_key,
)
from vanthor.observability.events import terminal_safe

EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2
PERIODS: tuple[str, ...] = get_args(BudgetPeriod)
# Larger than any budget anyone means, small enough to stay exact everywhere.
MAX_BUDGET = Decimal("1000000000")
MAX_BUDGET_DECIMALS = 9
MAX_REPORT_DAYS = 3660


def now() -> datetime:
    """The moment every budget of this process is read and written at:
    which UTC day and month a run counts for. One function, so that the
    ledger, ``agents show`` and the worker's look can't disagree about
    what day it is. Replaced in tests."""
    return datetime.now(UTC)


def open_store(path: Path) -> SQLiteUsageStore:
    """The one place the CLI chooses the usage backend."""
    return SQLiteUsageStore(path, clock=lambda: now())


def add_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    budget = sub.add_parser(
        "budget", help="show and change what this workspace may spend per day and per month"
    )
    actions = budget.add_subparsers(dest="action", required=True)

    show = actions.add_parser("show", help="the budgets, and what is spent and reserved")
    show.add_argument("--json", action="store_true", help="print JSON")

    setting = actions.add_parser(
        "set",
        help="set a budget, in the price table's currency (asks first, unless it lowers one)",
    )
    setting.add_argument(
        "period",
        choices=PERIODS,
        help="day and month: all runs of that UTC day or month together. "
        "run: the most any single run may reserve",
    )
    setting.add_argument(
        "amount",
        help="a decimal number, for example 2.50 (0: only runs whose every model is priced "
        "at 0 are started)",
    )

    clear = actions.add_parser("clear", help="remove a budget (asks first)")
    clear.add_argument("period", choices=(*PERIODS, "all"))

    release = actions.add_parser(
        "release",
        help="count a run by its known cost instead of an estimate: a reservation whose run "
        "died, or a run whose cost was unknown (asks first)",
    )
    release.add_argument("execution_id")
    for parser in (setting, clear, release):
        parser.add_argument(
            "--yes",
            action="store_true",
            help="confirm without being asked (needed when there is no terminal)",
        )

    usage = sub.add_parser("usage", help="what this workspace's recorded runs used and cost")
    usage.add_argument(
        "--by",
        choices=("day", "model", "route"),
        default="day",
        help="one line per day, per day and model, or per day and route of a named chain "
        "(chat/fast; '-' for calls no chain made)",
    )
    usage.add_argument(
        "--days", type=int, default=30, help="how many UTC days back, today included (default 30)"
    )
    usage.add_argument("--json", action="store_true", help="print JSON")


def run(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    try:
        if args.command == "usage":
            return _usage(args, settings, out, err)
        if args.action == "show":
            return _show(args, settings, out)
        if args.action == "set":
            return _set(args, settings, out, err, stdin)
        if args.action == "clear":
            return _clear(args, settings, out, err, stdin)
        return _release(args, settings, out, err, stdin)
    except (StorageError, ConfigurationError) as exc:
        print(terminal_safe(f"error: {exc.message}"), file=err)
        return EXIT_FAILED


# ---------------------------------------------------------------- for `run`
def priced_models(
    settings: Settings, *, scenario: bool, provider_name: str, model: str
) -> list[tuple[str, str]]:
    """The provider and model pairs a run with these settings may be answered by."""
    if scenario:
        return [(provider_name, model)]
    if settings.provider == "router" or chain_of(settings.provider) is not None:
        return [
            (
                route.provider,
                route.model or (DEFAULT_MOCK_MODEL if route.provider == "mock" else ""),
            )
            for route in settings.routes()
        ]
    return [(provider_name, model)]


def unpriced(prices: PriceTable, models: list[tuple[str, str]]) -> list[str]:
    """Which of ``models`` the price table has no price for."""
    return [
        f"{provider}/{model}"
        for provider, model in models
        if prices.price_for(provider, model) is None
    ]


def budget_problem(
    budgets: tuple[Budget, ...], prices: PriceTable, models: list[tuple[str, str]], scope: Scope
) -> str | None:
    """Why a run can't be held to this workspace's budgets, or None.

    Asked before the run starts. Without it, a run with an unpriced model
    would still be stopped (after its first call, as ``cost_unknown``) and
    charged its whole reservation. Saying so first costs nothing.
    """
    if not budgets:
        return None
    missing = unpriced(prices, models)
    if missing:
        return (
            f"{scope} has a spending budget, and there is no price for {', '.join(missing)} "
            "in VANTHOR_PRICE_TABLE: a run whose cost can't be computed is not started. "
            "Add a price (0 for a model that costs nothing), or see `vanthor budget show`"
        )
    return None


# ---------------------------------------------------------------- show
def _status(settings: Settings) -> BudgetStatus:
    path, scope = settings.database_path(), settings.scope()
    if not has_usage_tables(path):
        # Looking must not create or migrate a database.
        return BudgetStatus(scope=scope, now=datetime.now(UTC))
    return open_store(path).status(scope)


def _resets(period: str, now: datetime) -> datetime | None:
    if period == "day":
        return (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "month":
        first = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return (first + timedelta(days=32)).replace(day=1)
    return None


def _run_json(run: RunRecord) -> dict[str, object]:
    return {
        "execution_id": run.execution_id,
        "started_at": run.started_at.isoformat(),
        "status": run.status,
        "state": run.state or None,
        "currency": run.currency,
        "reserved": None if run.reserved is None else format_money(run.reserved),
        "expires_at": run.expires_at.isoformat(),
        "cost": None if run.cost is None else format_money(run.cost),
        "known_cost": format_money(run.known_cost),
        "counted": format_money(run.counted()),
    }


def _period_json(period: PeriodStatus, now: datetime) -> dict[str, object]:
    resets = _resets(period.period, now)
    return {
        "period": period.period,
        "key": period.key or None,
        "amount": format_money(period.amount),
        "currency": period.currency,
        "spent": format_money(period.spent),
        "reserved": format_money(period.reserved),
        "available": _signed(period.available),
        "other_currencies": list(period.other_currencies),
        "resets_at": None if resets is None else resets.isoformat(),
    }


def _signed(value: Decimal) -> str:
    return f"-{format_money(-value)}" if value < 0 else format_money(value)


def _warnings(settings: Settings, status: BudgetStatus) -> list[str]:
    if not status.periods:
        return []
    warnings: list[str] = []
    try:
        prices = settings.prices()
    except ConfigurationError as exc:
        return [f"the price table can't be read ({exc.message}): no run will be admitted"]
    if settings.price_table is None:
        warnings.append(
            "VANTHOR_PRICE_TABLE is not set: no cost can be computed, so no run will be admitted"
        )
    for period in status.periods:
        if period.currency != prices.currency:
            warnings.append(
                f"the {period.period} budget is in {period.currency} and the price table is in "
                f"{prices.currency}: no run will be admitted until one of them changes"
            )
        if period.other_currencies:
            warnings.append(
                f"runs of {period.key} were counted in {', '.join(period.other_currencies)} "
                f"and the {period.period} budget is in {period.currency}: they are in neither "
                f"sum, and no run will be admitted until that {period.period} is over"
            )
    if settings.max_cost is None and not any(p.period == "run" for p in status.periods):
        warnings.append(
            "there is no per-run limit (VANTHOR_MAX_COST or `vanthor budget set run`): each run "
            "reserves everything the budget has left, so a second run can't start while one is "
            "running, and a run whose cost can't be bounded (it was killed, or its model has "
            "no price) is charged all of it"
        )
    return warnings


def _show(args: argparse.Namespace, settings: Settings, out: TextIO) -> int:
    status = _status(settings)
    scope, now = status.scope, status.now
    warnings = _warnings(settings, status)
    if args.json:
        shown = {
            "user_id": scope.user_id,
            "workspace_id": scope.workspace_id,
            "database": str(settings.database_path()),
            "now": now.isoformat(),
            "time_zone": "UTC",
            "budgets": [_period_json(period, now) for period in status.periods],
            "open_runs": [_run_json(run) for run in status.open_runs],
            "estimates": [_run_json(run) for run in status.estimates],
            "warnings": warnings,
        }
        print(json.dumps(shown, indent=2), file=out)
        return EXIT_OK
    print(terminal_safe(f"Budgets for {scope} (days and months are UTC):"), file=out)
    if not status.periods:
        print("  (none: only each run's own limits apply)", file=out)
    for period in status.periods:
        if period.period == "run":
            line = f"  run    {format_money(period.amount)} {period.currency} at most per run"
        else:
            resets = _resets(period.period, now)
            when = f", resets {resets:%Y-%m-%d %H:%M} UTC" if resets else ""
            line = (
                f"  {period.period:<6} {format_money(period.amount)} {period.currency} for "
                f"{period.key}: {format_money(period.spent)} spent, "
                f"{format_money(period.reserved)} reserved, {_signed(period.available)} left{when}"
            )
        print(terminal_safe(line), file=out)
    if status.open_runs:
        print("Runs that have not reported their usage:", file=out)
        for run in status.open_runs:
            held = "nothing reserved" if run.reserved is None else f"{format_money(run.reserved)}"
            state = (
                f"its time limit passed at {run.expires_at:%Y-%m-%d %H:%M} UTC: if it is not "
                f"running any more, `vanthor budget release {run.execution_id}`"
                if run.is_estimate(now)
                else "running, or just ended"
            )
            line = f"  {run.execution_id}  {held} {run.currency} reserved  ({state})"
            print(terminal_safe(line), file=out)
    if status.estimates:
        print("Runs this month whose cost is unknown, counted by an estimate:", file=out)
        for run in status.estimates:
            line = (
                f"  {run.execution_id}  {format_money(run.charged)} {run.currency} counted, "
                f"{format_money(run.known_cost)} known  "
                f"(`vanthor budget release {run.execution_id}` counts only the known part)"
            )
            print(terminal_safe(line), file=out)
    for warning in warnings:
        print(terminal_safe(f"Warning: {warning}."), file=out)
    return EXIT_OK


# ---------------------------------------------------------------- changes
def _parse_amount(text: str) -> Decimal | None:
    try:
        amount = Decimal(text)
    except InvalidOperation:
        return None
    if not amount.is_finite() or not 0 <= amount <= MAX_BUDGET:
        return None
    exponent = amount.as_tuple().exponent
    if isinstance(exponent, int) and -exponent > MAX_BUDGET_DECIMALS:
        return None
    return amount


def _confirmed(question: str, args: argparse.Namespace, stdin: TextIO, err: TextIO) -> str | None:
    """How the change was confirmed, or None (after saying so) when it wasn't."""
    approved, method = confirm(question, stdin=stdin, err=err, assume_yes=args.yes)
    if approved:
        return method
    reason = (
        "there is no terminal to ask on: use --yes to confirm"
        if method == "non_interactive"
        else "not confirmed"
    )
    print(f"Nothing was changed ({reason}).", file=err)
    return None


def _set(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    period: BudgetPeriod = args.period
    amount = _parse_amount(args.amount)
    if amount is None:
        print(
            f"error: the amount must be a number from 0 to {MAX_BUDGET} with at most "
            f"{MAX_BUDGET_DECIMALS} decimal places",
            file=err,
        )
        return EXIT_USAGE
    if settings.price_table is None:
        # A budget is compared with costs, and costs come from prices.
        print(
            "error: a budget is in the price table's currency, and VANTHOR_PRICE_TABLE is not "
            "set. Without prices no cost can be computed and a budget would stop every run.",
            file=err,
        )
        return EXIT_USAGE
    currency = settings.prices().currency
    path, scope = settings.database_path(), settings.scope()
    current = {budget.period: budget for budget in read_budgets(path, scope)}.get(period)
    if current is not None and (current.amount, current.currency) == (amount, currency):
        print(
            terminal_safe(
                f"Nothing to change: the {period} budget for {scope} is already "
                f"{format_money(amount)} {currency}."
            ),
            file=out,
        )
        return EXIT_OK
    before = None if current is None else f"{format_money(current.amount)} {current.currency}"
    after = f"{format_money(amount)} {currency}"
    lowering = current is not None and current.currency == currency and amount < current.amount
    method = "not_required"
    if not lowering:
        # A new budget is also a statement of what may be spent, so it is
        # confirmed like a raise.
        question = (
            f"Set the {period} budget for {scope} to {after}?"
            if before is None
            else f"Change the {period} budget for {scope} from {before} to {after}?"
        )
        confirmed = _confirmed(question, args, stdin, err)
        if confirmed is None:
            return EXIT_FAILED
        method = confirmed
    # The store writes only if the budget is still the one that was read
    # above: the question that was confirmed, the decision that a lowering
    # needs no question, and the "from" below were all about that budget.
    record = open_store(path).set_budget(
        scope,
        period,
        amount,
        currency,
        expected=current,
        audit=AuditEntry(
            type=BUDGET_CHANGED,
            actor=security.actor(),
            data={
                "period": period,
                "from": before,
                "to": after,
                "confirmation": method,
            },
        ),
    )
    print(terminal_safe(f"{period} budget for {scope}: {before or 'none'} -> {after}."), file=out)
    print(f"  recorded as audit record {record.sequence}", file=out)
    has_run_limit = settings.max_cost is not None or any(
        budget.period == "run" for budget in read_budgets(path, scope)
    )
    if not has_run_limit:
        # Said where the budget is set, because it is felt later: a run with
        # no limit of its own holds the whole remaining budget while it runs.
        print(
            "Note: there is no per-run limit, so each run reserves all the budget has left. "
            "Set one with `vanthor budget set run AMOUNT` (or VANTHOR_MAX_COST).",
            file=err,
        )
    return EXIT_OK


def _clear(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    path, scope = settings.database_path(), settings.scope()
    existing = {budget.period: budget for budget in read_budgets(path, scope)}
    wanted = [p for p in existing if args.period in ("all", p)]
    if not wanted:
        which = "no budget" if args.period == "all" else f"no {args.period} budget"
        print(terminal_safe(f"Nothing to change: there is {which} for {scope}."), file=out)
        return EXIT_OK
    names = ", ".join(wanted)
    method = _confirmed(
        f"Remove the {names} budget(s) for {scope}? Runs there will no longer be held to them.",
        args,
        stdin,
        err,
    )
    if method is None:
        return EXIT_FAILED
    store = open_store(path)
    for period in wanted:
        budget = existing[period]
        record = store.clear_budget(
            scope,
            period,
            expected=budget,
            audit=AuditEntry(
                type=BUDGET_CHANGED,
                actor=security.actor(),
                data={
                    "period": period,
                    "from": f"{format_money(budget.amount)} {budget.currency}",
                    "to": None,
                    "confirmation": method,
                },
            ),
        )
        print(terminal_safe(f"{period} budget for {scope}: removed."), file=out)
        print(f"  recorded as audit record {record.sequence}", file=out)
    return EXIT_OK


def _release(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    execution_id: str = args.execution_id
    if re.fullmatch(IDENTIFIER_PATTERN, execution_id) is None:
        print("error: that is not an execution ID", file=err)
        return EXIT_USAGE
    path, scope = settings.database_path(), settings.scope()
    if not has_usage_tables(path):
        print(terminal_safe(f"error: no run {execution_id} is recorded for {scope}"), file=err)
        return EXIT_FAILED
    method = _confirmed(
        f"Count run {execution_id} in {scope} by its known cost only? What it may have spent "
        "beyond that will not count against the budget.",
        args,
        stdin,
        err,
    )
    if method is None:
        return EXIT_FAILED
    released = open_store(path).release(
        scope,
        execution_id,
        audit=AuditEntry(
            type=BUDGET_RELEASED,
            actor=security.actor(),
            data={"run": execution_id, "confirmation": method},
        ),
    )
    print(
        terminal_safe(
            f"Run {execution_id} now counts {format_money(released.charged)} "
            f"{released.currency} against the budgets of {scope}."
        ),
        file=out,
    )
    return EXIT_OK


# ---------------------------------------------------------------- usage
def _row_json(row: UsageRow, by: str) -> dict[str, object]:
    shown: dict[str, object] = {"day": row.day}
    if by == "model":
        shown |= {"provider": row.provider, "model": row.model}
    if by == "route":
        shown |= {"route": row.route}
    return shown | {
        "runs": row.runs,
        "model_calls": row.calls,
        "input_tokens": row.input_tokens,
        "output_tokens": row.output_tokens,
        "currency": row.currency,
        "known_cost": format_money(row.known_cost),
        "cost_complete": row.unknown == 0,
        "unknown": row.unknown,
    }


def _usage(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    if not 1 <= args.days <= MAX_REPORT_DAYS:
        print(f"error: --days must be between 1 and {MAX_REPORT_DAYS}", file=err)
        return EXIT_USAGE
    path, scope = settings.database_path(), settings.scope()
    since = day_key(datetime.now(UTC) - timedelta(days=args.days - 1))
    # A report only looks: it is read from the database as it is, at the
    # schema version it has, and nothing is migrated or created (ADR-0024,
    # decision 29).
    rows = read_report(path, scope, by=args.by, since_day=since)
    if args.json:
        shown = {
            "user_id": scope.user_id,
            "workspace_id": scope.workspace_id,
            "since": since,
            "time_zone": "UTC",
            "by": args.by,
            "rows": [_row_json(row, args.by) for row in rows],
        }
        print(json.dumps(shown, indent=2), file=out)
        return EXIT_OK
    print(terminal_safe(f"[USAGE] {scope}, since {since} (UTC days)"), file=err)
    if not rows:
        print(
            "No recorded runs. Runs are recorded when the workspace has a budget "
            "(`vanthor budget set`) or with VANTHOR_RECORD_USAGE=true.",
            file=out,
        )
        return EXIT_OK
    for row in rows:
        who = f"{row.provider}/{row.model}  " if args.by == "model" else ""
        if args.by == "route":
            # "-" for what no chain was asked for: a provider called directly.
            who = f"{row.route or '-'}  "
        cost = f"{format_money(row.known_cost)} {row.currency}"
        if row.unknown:
            cost = f"at least {cost} ({row.unknown} with unknown cost)"
        line = (
            f"{row.day}  {who}{row.runs} run(s), {row.calls} model call(s), "
            f"{row.input_tokens} in / {row.output_tokens} out tokens, {cost}"
        )
        print(terminal_safe(line), file=out)
    return EXIT_OK
