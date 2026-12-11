"""``vanthor status`` and ``vanthor inbox``: the operator view (ADR-0024, section 7).

One screen that answers "is the box alive, what waits for me, what is it
spending", and one list of everything that waits for a person, each with the
command that shows it and the commands that answer it.

**Both only look.** Every number is one an existing command already prints
(``agents tasks``, ``agents metrics``, ``usage``, ``budget show``,
``knowledge proposals list``, ``forge assign list``). The rules, each held
by ``tests/security/test_status_gate.py``:

* **Nothing is created, migrated or written.** Every store is opened for
  reading only, by SQLite itself (``mode=ro``, decision 63), the database is
  read at the schema version it has, and the file is the same bytes
  afterwards. A missing database is an empty screen. After a writer that
  stopped mid-write, both commands fail with a sentence that says so: a
  look does not repair.
* **Nothing is decided.** There is no flag that approves, retries, releases
  or cancels, and no "approve all". Each gate keeps its own command and its
  own question, which only a person at a terminal answers (ADR-0026,
  decision 13): the inbox names that command and stops there.
* **Nothing listens and nothing is sent.** No socket, no server, no web page
  (decision 7). ``--json`` is the seam for whatever reads this later.
* **No text a model wrote is on the screen.** The screen has counts, IDs and
  the names and titles a person typed. An objective is not shown (a
  delegated task's objective was written by a model), and neither is an
  answer, a plan or an error message: the command that shows one of those is
  the one that already prints it safely.
* **This module opens no store that decides.** The Forge store and the
  proposal store are each imported by their own command and nothing else,
  and that stays so: ``cli/main.py`` hands this module one function of each
  (``waiting``), which looks and returns lines.

What the plan names and is not built yet is said on the screen, not left
out: the worker's last-seen mark and the last backup come with slice 5, and
approval requests with slice 7.
"""

from __future__ import annotations

import argparse
import json
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import TextIO

from vanthor.cli import budget as budget_cli
from vanthor.cli.worker import read_store
from vanthor.config.settings import Settings
from vanthor.core.errors import ConfigurationError, StorageError
from vanthor.gateway.accounting import format_money
from vanthor.memory import Scope
from vanthor.memory.agents import AgentRecord, QueueOverview, RunRecord
from vanthor.memory.sqlite import LATEST_VERSION
from vanthor.memory.sqlite_agents import has_agent_tables
from vanthor.memory.sqlite_overview import read_schema_version, read_workspaces
from vanthor.memory.sqlite_usage import (
    read_agent_periods,
    read_chain_use,
    read_report,
    read_status,
)
from vanthor.memory.usage import (
    AgentAllowance,
    BudgetStatus,
    ChainUse,
    UsageRow,
    day_key,
)
from vanthor.observability.events import terminal_safe

EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2
# How many failed tasks the inbox lists unless told otherwise. The count on
# the screen is always of all of them.
DEFAULT_INBOX_LIMIT = 20
MAX_INBOX_LIMIT = 1000
MAX_WATCH_SECONDS = 3600
# Home, then clear: the two sequences a redraw needs. Written only to a
# terminal, and only by ``--watch``.
_CLEAR = "\x1b[H\x1b[2J"
_LABEL_WIDTH = 13
_MAX_DETAIL = 60

# What the plan names for this screen and a later slice builds. Said on the
# screen and in the JSON document, so that an absent line is not read as
# "nothing there".
NOT_BUILT: tuple[tuple[str, str], ...] = (
    ("approvals", "approval requests of background runs (slice 7)"),
    (
        "worker_last_seen",
        "the worker's last-seen mark (slice 5): the newest task run stands in for it",
    ),
    ("last_backup", "the age of the last backup (slice 5)"),
)


@dataclass(frozen=True)
class Waiting:
    """One thing that waits for a person.

    ``what`` is the harness's words and ``detail`` is text a person typed
    (an agent's name, a repository's, an assignment's title). Nothing a
    model wrote goes into either. ``show`` is the command that prints the
    thing, and ``answers`` are the commands that decide it: they are named,
    never run.
    """

    kind: str
    id: str
    what: str
    detail: str = ""
    show: str = ""
    answers: tuple[str, ...] = ()
    since: datetime | None = None


# A function of the command that owns a gate: what waits there, for one
# workspace, read without changing anything.
Source = Callable[[Path, Scope], tuple[Waiting, ...]]
# A function of a command that owns a store: lines for the screen's notes,
# for one workspace, read without changing anything. In the harness's words
# and with counts only (the Claude Code coder's runs of today, ADR-0026).
Noting = Callable[[Path, Scope], tuple[str, ...]]
# Why runs are stopped, or None: the stop command's own question. The view
# is handed it and uses only whether there is an answer. The answer's words
# name the stop file's path, so they are not printed here and are not in the
# JSON document (decision 70): `vanthor stop --status` is the command that
# says where the file is and why it counts.
Stopped = Callable[[], str | None]
# Whether the account at the command line may be shown another workspace of
# the same user (``--all-workspaces``): the members command's own question
# (ADR-0024, section 9). The view is handed it and reads no members list.
MayLook = Callable[[Scope], bool]
_RUNS_HELD = (
    "SET: no run starts, and running ones end before their next step "
    "(`vanthor stop --status` says why, `vanthor stop --clear` removes it)"
)


@dataclass(frozen=True)
class _Snapshot:
    """Everything one draw of the screen is made of, for one workspace."""

    scope: Scope
    now: datetime
    database: Path
    size_bytes: int | None
    version: int | None
    stopped: bool
    queue: QueueOverview | None
    waiting: tuple[Waiting, ...]
    failed_total: int
    budget: BudgetStatus
    today: tuple[UsageRow, ...]
    by_model: tuple[UsageRow, ...]
    by_route: tuple[UsageRow, ...]
    chains: tuple[ChainUse, ...]
    agents: tuple[tuple[str, str], ...]
    notes: tuple[str, ...]


def add_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    status = sub.add_parser(
        "status",
        help="one screen: the worker's last run, what waits for a person, the queue, "
        "spending, the agents, the database. Reads only",
    )
    status.add_argument(
        "--all-workspaces",
        action="store_true",
        help="one screen for each workspace of this user that has something stored",
    )
    status.add_argument(
        "--watch",
        type=int,
        metavar="N",
        help=f"draw it again every N seconds (1 to {MAX_WATCH_SECONDS}) until Ctrl-C",
    )
    status.add_argument("--json", action="store_true", help="print one JSON document")

    inbox = sub.add_parser(
        "inbox",
        help="everything that waits for a person, each with the command that shows it and "
        "the commands that answer it. Reads only: nothing is decided here",
    )
    inbox.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_INBOX_LIMIT,
        help=f"how many failed tasks to list, newest first (default {DEFAULT_INBOX_LIMIT})",
    )
    inbox.add_argument("--json", action="store_true", help="print one JSON document")


def run(
    args: argparse.Namespace,
    settings: Settings,
    out: TextIO,
    err: TextIO,
    *,
    sources: Sequence[Source],
    stopped: Stopped,
    sleep: Callable[[float], None] = time.sleep,
    noting: Sequence[Noting] = (),
    may_look: MayLook | None = None,
) -> int:
    try:
        if args.command == "inbox":
            return _inbox(args, settings, out, err, sources)
        return _status(args, settings, out, err, sources, stopped, sleep, noting, may_look)
    except StorageError as exc:
        print(terminal_safe(f"error: {exc.message}"), file=err)
        return EXIT_FAILED


# ---------------------------------------------------------------- looking
def _failed_tasks(path: Path, scope: Scope, limit: int) -> tuple[Waiting, ...]:
    if not has_agent_tables(path):
        return ()
    return tuple(
        Waiting(
            kind="task.failed",
            id=task.id,
            what="Failed task that can be retried",
            # The agent's name and a code of the harness's own. Not the
            # objective and not the error's message: either may be a
            # model's or a provider's text.
            detail=f"agent {task.agent_id}" + (f", {task.error_code}" if task.error_code else ""),
            show=f"vanthor agents task {task.id}",
            answers=(f"vanthor agents retry {task.id}",),
            since=task.finished_at or task.updated_at,
        )
        for task in read_store(path).list_tasks(scope, status="failed", limit=limit)
    )


def _reservations(budget: BudgetStatus) -> tuple[Waiting, ...]:
    """The runs ``budget show`` says a person may release: a reservation
    whose run is taken to be dead, and a settled run counted by an estimate."""
    held = [run for run in budget.open_runs if run.is_estimate(budget.now)]
    return tuple(
        Waiting(
            kind="budget.release",
            id=run.execution_id,
            what=(
                "Reservation of a run past its time limit"
                if run.status == "open"
                else "Run of unknown cost, counted by an estimate"
            ),
            detail=f"{format_money(run.counted())} {run.currency} counted",
            show="vanthor budget show",
            answers=(f"vanthor budget release {run.execution_id}",),
            since=run.started_at,
        )
        for run in (*held, *budget.estimates)
    )


def _waiting(
    path: Path, scope: Scope, sources: Sequence[Source], budget: BudgetStatus, limit: int
) -> tuple[Waiting, ...]:
    found: list[Waiting] = []
    for source in sources:
        found.extend(source(path, scope))
    found.extend(_failed_tasks(path, scope, limit))
    found.extend(_reservations(budget))
    return tuple(found)


def _agent_word(
    settings: Settings, path: Path, scope: Scope, agent: AgentRecord, now: datetime
) -> str:
    """One word about an agent, from what ``agents show`` prints: whether a
    person disabled it, and whether its own budget has anything left. What
    decides is the reservation a run makes, not this."""
    if agent.status != "enabled":
        return agent.status
    config = agent.config
    if (config.budget_day, config.budget_month) == (None, None):
        return "ok"
    try:
        currency = settings.prices().currency
    except ConfigurationError:
        return "budget not read (the price table can't be read)"
    periods = read_agent_periods(
        path,
        scope,
        AgentAllowance(agent_id=agent.id, day=config.budget_day, month=config.budget_month),
        currency=currency,
        now=now,
    )
    if any(period.other_currencies for period in periods):
        return "budget blocked (runs in another currency)"
    used_up = [period.period for period in periods if period.available <= 0]
    return f"{'/'.join(used_up)} budget used up (waits)" if used_up else "ok"


def _known_version(path: Path) -> int | None:
    """The database's schema version, or None when there is no file.

    **A file a newer VANTHOR wrote is refused here, once, before anything is
    read from it** (decision 64). Its tables may mean something this code
    does not know. The agents' reader refuses such a file too, but only
    where there are agents' tables, and the ledger's reader does not ask:
    the refusal must not depend on which tables a file happens to have.
    """
    version = read_schema_version(path)
    if version is not None and version > LATEST_VERSION:
        raise StorageError(
            f"the database at {path} has schema version {version}, and this VANTHOR "
            f"only knows versions up to {LATEST_VERSION}: upgrade VANTHOR to use it"
        )
    return version


def _look(
    settings: Settings,
    scope: Scope,
    sources: Sequence[Source],
    stopped: Stopped,
    *,
    limit: int,
    noting: Sequence[Noting] = (),
) -> _Snapshot:
    path, now = settings.database_path(), budget_cli.now()
    notes: list[str] = []
    for note in noting:
        notes.extend(note(path, scope))
    try:
        size: int | None = path.stat().st_size if path.is_file() else None
    except OSError:
        size = None
    version = _known_version(path)
    if version is not None and version < LATEST_VERSION:
        notes.append(
            f"the database is at schema version {version} and this VANTHOR writes "
            f"{LATEST_VERSION}: it was read as it is. The next command that changes "
            "something brings it up to date"
        )
    queue: QueueOverview | None = None
    agents: tuple[tuple[str, str], ...] = ()
    if has_agent_tables(path):
        store = read_store(path)
        queue = store.overview(scope, now=now)
        agents = tuple(
            (agent.id, _agent_word(settings, path, scope, agent, now))
            for agent in store.list_agents(scope)
        )
    budget = read_status(path, scope, now=now)
    today = day_key(now)
    return _Snapshot(
        scope=scope,
        now=now,
        database=path,
        size_bytes=size,
        version=version,
        stopped=stopped() is not None,
        queue=queue,
        waiting=_waiting(path, scope, sources, budget, limit),
        failed_total=0 if queue is None else queue.count("failed"),
        budget=budget,
        today=read_report(path, scope, by="day", since_day=today),
        by_model=read_report(path, scope, by="model", since_day=today),
        by_route=read_report(path, scope, by="route", since_day=today),
        chains=read_chain_use(path, scope, since_day=today),
        agents=agents,
        notes=tuple(notes),
    )


# ---------------------------------------------------------------- words
def _ago(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 120:
        return f"{int(seconds)} s"
    if seconds < 2 * 3600:
        return f"{int(seconds // 60)} min"
    if seconds < 48 * 3600:
        return f"{int(seconds // 3600)} h"
    return f"{int(seconds // 86400)} days"


def _size(size: int) -> str:
    if size < 1024:
        return f"{size} bytes"
    if size < 1024 * 1024:
        return f"{size / 1024:.0f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def _clipped(text: str, width: int = _MAX_DETAIL) -> str:
    text = " ".join(terminal_safe(text).split())
    return text if len(text) <= width else text[: width - 3] + "..."


def _cost(row: UsageRow) -> str:
    cost = f"{format_money(row.known_cost)} {row.currency}"
    return f"at least {cost} ({row.unknown} with unknown cost)" if row.unknown else cost


_KIND_WORDS: tuple[tuple[str, str, str], ...] = (
    ("forge.requirement", "Forge requirement", "Forge requirements"),
    ("forge.plan", "Forge plan", "Forge plans"),
    ("forge.push", "Forge change set", "Forge change sets"),
    ("forge.fix", "Forge CI failure", "Forge CI failures"),
    ("forge.failed", "failed Forge assignment", "failed Forge assignments"),
    ("forge.invalid", "unreadable Forge assignment", "unreadable Forge assignments"),
    ("forge.more", "Forge list cut at its limit", "Forge lists cut at their limit"),
    ("proposal", "knowledge proposal", "knowledge proposals"),
    ("proposal.unreadable", "unreadable knowledge proposal", "unreadable knowledge proposals"),
    ("proposal.more", "proposal list cut at its limit", "proposal lists cut at their limit"),
    ("task.failed", "failed task", "failed tasks"),
    ("budget.release", "reservation to release", "reservations to release"),
)


def _counts(snapshot: _Snapshot) -> list[tuple[str, int]]:
    """How many of each kind wait. Failed tasks are counted from the queue,
    not from the lines, which are cut at a limit."""
    counts: dict[str, int] = {}
    for item in snapshot.waiting:
        counts[item.kind] = counts.get(item.kind, 0) + 1
    if snapshot.failed_total:
        counts["task.failed"] = snapshot.failed_total
    return [(kind, counts[kind]) for kind, _one, _many in _KIND_WORDS if counts.get(kind)]


def _waiting_words(snapshot: _Snapshot) -> str:
    words = {kind: (one, many) for kind, one, many in _KIND_WORDS}
    parts = [f"{count} {words[kind][0 if count == 1 else 1]}" for kind, count in _counts(snapshot)]
    return "   ".join(parts) if parts else "nothing"


def _worker_line(run: RunRecord | None, now: datetime) -> str:
    if run is None:
        return "no task has run in this workspace"
    ended = "still running" if run.finished_at is None else run.outcome
    return (
        f"last task run started {run.started_at:%Y-%m-%d %H:%M:%S} UTC "
        f"({_ago((now - run.started_at).total_seconds())} ago) by {run.worker}: {ended}"
    )


def _queue_line(queue: QueueOverview | None) -> str:
    if queue is None:
        return "no agents and no tasks"
    queued, running = queue.count("queued"), queue.count("running")
    later = queued - queue.due
    line = f"{queued} queued"
    if queued:
        line += f" ({queue.due} due now" + (f", {later} waiting for their time)" if later else ")")
    line += f", {running} running"
    if queue.lease_expired:
        line += f" ({queue.lease_expired} past their lease: the next worker takes them back)"
    return line + f", {queue.failed_today} failed today"


def _spending_lines(snapshot: _Snapshot) -> list[str]:
    lines: list[str] = []
    periods = [period for period in snapshot.budget.periods if period.period != "run"]
    if periods:
        # One currency: one "held" at the end, of the widest period (a
        # reservation of today is in the month's sum too), and the currency
        # is the one just named. Two currencies: each period says its own,
        # because a bare number after "50 EUR" would be read as EUR when it
        # is the day budget's USD (decision 68).
        one_currency = len({period.currency for period in periods}) == 1
        parts = [
            f"{'today' if period.period == 'day' else 'month'} {format_money(period.spent)} of "
            f"{format_money(period.amount)} {period.currency}"
            + ("" if one_currency else f" (held {format_money(period.reserved)} {period.currency})")
            for period in periods
        ]
        held = f"   held {format_money(periods[-1].reserved)}" if one_currency else ""
        lines.append("   ".join(parts) + held)
        if any(period.other_currencies for period in periods):
            lines.append(
                "runs were counted in another currency: nothing is admitted (`vanthor budget show`)"
            )
    else:
        lines.append("no day or month budget (`vanthor budget set`)")
    if snapshot.today:
        lines.append(
            "recorded today: "
            + ", ".join(f"{row.runs} run(s), {_cost(row)}" for row in snapshot.today)
        )
    if snapshot.by_model:
        lines.append(
            "by model: "
            + ", ".join(f"{row.provider}/{row.model} {_cost(row)}" for row in snapshot.by_model)
        )
    if any(row.route for row in snapshot.by_route):
        lines.append(
            "by route: "
            + ", ".join(f"{row.route or '-'} {_cost(row)}" for row in snapshot.by_route)
        )
    for chain in snapshot.chains:
        unmetered = [
            f"{route.route} {route.unmetered} of {route.calls} call(s) unmetered"
            for route in chain.routes
            if route.unmetered
        ]
        lines.append(
            f"routes used: {chain.chain}: {chain.moved_on} of {chain.runs} run(s) recorded "
            "today used more than one route" + ("; " + ", ".join(unmetered) if unmetered else "")
        )
    return lines


def _database_line(snapshot: _Snapshot) -> str:
    if snapshot.size_bytes is None or snapshot.version is None:
        return f"none at {snapshot.database}"
    line = f"{_size(snapshot.size_bytes)}, schema version {snapshot.version}"
    oldest = None if snapshot.queue is None else snapshot.queue.oldest_run_at
    if oldest is not None:
        line += f", oldest stored run {oldest:%Y-%m-%d}"
    return line


def _lines(snapshot: _Snapshot) -> list[str]:
    def row(label: str, text: str) -> str:
        return f"{label:<{_LABEL_WIDTH}}{text}"

    queue = snapshot.queue
    lines = [
        f"VANTHOR status: {snapshot.scope}, {snapshot.now:%Y-%m-%d %H:%M:%S} UTC",
        row("worker", _worker_line(None if queue is None else queue.last_run, snapshot.now)),
        row("stop file", _RUNS_HELD if snapshot.stopped else "not set"),
        row(
            "waiting",
            _waiting_words(snapshot)
            + ("   (`vanthor inbox` lists them)" if snapshot.waiting else ""),
        ),
        row("queue", _queue_line(queue)),
    ]
    for index, text in enumerate(_spending_lines(snapshot)):
        lines.append(row("spending" if index == 0 else "", text))
    lines.append(
        row(
            "agents",
            "   ".join(f"{name} {word}" for name, word in snapshot.agents) or "none",
        )
    )
    lines.append(row("database", _database_line(snapshot)))
    for note in snapshot.notes:
        lines.append(row("note", note))
    for index, (_key, text) in enumerate(NOT_BUILT):
        lines.append(row("not yet" if index == 0 else "", text))
    return lines


# ---------------------------------------------------------------- JSON
def _iso(moment: datetime | None) -> str | None:
    return None if moment is None else moment.isoformat()


def _waiting_json(item: Waiting) -> dict[str, object]:
    return {
        "kind": item.kind,
        "id": item.id,
        "what": item.what,
        "detail": item.detail,
        "show": item.show,
        "answers": list(item.answers),
        "since": _iso(item.since),
    }


def _usage_json(row: UsageRow, *names: str) -> dict[str, object]:
    shown: dict[str, object] = {name: getattr(row, name) for name in names}
    shown.update(
        runs=row.runs,
        calls=row.calls,
        currency=row.currency,
        known_cost=format_money(row.known_cost),
        unknown=row.unknown,
    )
    return shown


def _signed(value: Decimal) -> str:
    return f"-{format_money(-value)}" if value < 0 else format_money(value)


def _json(snapshot: _Snapshot) -> dict[str, object]:
    queue = snapshot.queue
    last = None if queue is None else queue.last_run
    return {
        "user_id": snapshot.scope.user_id,
        "workspace_id": snapshot.scope.workspace_id,
        "now": snapshot.now.isoformat(),
        "time_zone": "UTC",
        "worker": {
            "last_run": None
            if last is None
            else {
                "task": last.task_id,
                "run": last.run,
                "agent": last.agent_id,
                "worker": last.worker,
                "started_at": last.started_at.isoformat(),
                "finished_at": _iso(last.finished_at),
                "outcome": last.outcome,
            },
        },
        "stop_file": {"set": snapshot.stopped},
        "waiting": {
            "counts": dict(_counts(snapshot)),
            "items": [_waiting_json(item) for item in snapshot.waiting],
        },
        "queue": None
        if queue is None
        else {
            "tasks": dict(queue.tasks),
            "due": queue.due,
            "lease_expired": queue.lease_expired,
            "failed_today": queue.failed_today,
        },
        "spending": {
            "budgets": [
                {
                    "period": period.period,
                    "key": period.key or None,
                    "amount": format_money(period.amount),
                    "currency": period.currency,
                    "spent": format_money(period.spent),
                    "reserved": format_money(period.reserved),
                    "available": _signed(period.available),
                    "other_currencies": list(period.other_currencies),
                }
                for period in snapshot.budget.periods
            ],
            "today": [_usage_json(row) for row in snapshot.today],
            "by_model": [_usage_json(row, "provider", "model") for row in snapshot.by_model],
            "by_route": [_usage_json(row, "route") for row in snapshot.by_route],
            "chains": [
                {
                    "chain": chain.chain,
                    "runs": chain.runs,
                    "moved_on": chain.moved_on,
                    "routes": [
                        {
                            "route": route.route,
                            "runs": route.runs,
                            "calls": route.calls,
                            "unmetered": route.unmetered,
                        }
                        for route in chain.routes
                    ],
                }
                for chain in snapshot.chains
            ],
        },
        "agents": [{"id": name, "state": word} for name, word in snapshot.agents],
        "database": {
            "path": str(snapshot.database),
            "size_bytes": snapshot.size_bytes,
            "schema_version": snapshot.version,
            "latest_schema_version": LATEST_VERSION,
            "oldest_run_at": _iso(None if queue is None else queue.oldest_run_at),
        },
        "notes": list(snapshot.notes),
        "not_built": dict(NOT_BUILT),
    }


# ---------------------------------------------------------------- status
def _scopes(
    args: argparse.Namespace, settings: Settings, may_look: MayLook | None = None
) -> tuple[list[Scope], int, int]:
    """The workspaces to draw, and how many stored names were left out.

    A stored workspace name is whatever a row holds. One that is not a name
    VANTHOR accepts (a row somebody edited, or a rule that got stricter) can
    belong to no command, so it is counted and passed over: one such row
    must not take the screen away from every other workspace (decision 65).
    """
    own = settings.scope()
    if not args.all_workspaces:
        return [own], 0, 0
    # This user's workspaces and no other user's. The one the command was
    # started in is shown also when nothing is stored for it.
    names = set(read_workspaces(settings.database_path(), own.user_id)) | {own.workspace_id}
    scopes: list[Scope] = []
    closed = 0
    for name in sorted(names):
        try:
            scope = Scope(user_id=own.user_id, workspace_id=name)
        except ValueError:
            continue
        if scope != own and may_look is not None and not may_look(scope):
            # A workspace with a members list shows itself only to an
            # account with a role that reads there (ADR-0024, section 9).
            # It is counted, so that a missing screen is not "nothing there".
            closed += 1
            continue
        scopes.append(scope)
    return scopes, len(names) - len(scopes) - closed, closed


def _unreadable_words(count: int) -> str:
    return (
        f"{count} stored workspace name(s) are not names VANTHOR accepts and are not shown: "
        "no command can be run in such a workspace"
    )


def _screen(
    args: argparse.Namespace,
    settings: Settings,
    sources: Sequence[Source],
    stopped: Stopped,
    noting: Sequence[Noting] = (),
    may_look: MayLook | None = None,
) -> list[str]:
    """One draw, as lines. Everything is read before a line exists, so a
    read that fails leaves nothing half drawn."""
    scopes, unreadable, closed = _scopes(args, settings, may_look)
    snapshots = [
        _look(settings, scope, sources, stopped, limit=DEFAULT_INBOX_LIMIT, noting=noting)
        for scope in scopes
    ]
    if args.json:
        documents = [_json(snapshot) for snapshot in snapshots]
        shown: object = (
            {
                "workspaces": documents,
                "unreadable_workspaces": unreadable,
                "workspaces_not_shown": closed,
            }
            if args.all_workspaces
            else documents[0]
        )
        return [json.dumps(shown, indent=2)]
    lines: list[str] = []
    for index, snapshot in enumerate(snapshots):
        if index:
            lines.append("")
        lines.extend(terminal_safe(line) for line in _lines(snapshot))
    if unreadable:
        lines.extend(("", f"{'note':<{_LABEL_WIDTH}}{_unreadable_words(unreadable)}"))
    if closed:
        lines.extend(
            (
                "",
                f"{'note':<{_LABEL_WIDTH}}{closed} workspace(s) have a members list on which "
                "this account has no role that reads: not shown",
            )
        )
    return lines


def _status(
    args: argparse.Namespace,
    settings: Settings,
    out: TextIO,
    err: TextIO,
    sources: Sequence[Source],
    stopped: Stopped,
    sleep: Callable[[float], None],
    noting: Sequence[Noting] = (),
    may_look: MayLook | None = None,
) -> int:
    if args.watch is None:
        for line in _screen(args, settings, sources, stopped, noting, may_look):
            print(line, file=out)
        return EXIT_OK
    if not 1 <= args.watch <= MAX_WATCH_SECONDS:
        print(f"error: --watch must be between 1 and {MAX_WATCH_SECONDS}", file=err)
        return EXIT_USAGE
    if args.json:
        # One document is what a reader of --json is promised. A stream of
        # them is another format, and a reader can call the command again.
        print("error: --watch draws a screen: it does not go with --json", file=err)
        return EXIT_USAGE
    try:
        return _watch(args, settings, out, sources, stopped, sleep, noting, may_look)
    except KeyboardInterrupt:
        # Ctrl-C is how a watch ends: not an error.
        print(file=out)
        return EXIT_OK
    except BrokenPipeError:
        # Whatever read the screens went away (`| head`): the other way a
        # watch ends. Closing the stream drops what could not be written, so
        # that the interpreter does not try once more when it exits and end
        # with a traceback.
        try:
            out.close()
        except (OSError, ValueError):
            return EXIT_OK
        return EXIT_OK


def _watch(
    args: argparse.Namespace,
    settings: Settings,
    out: TextIO,
    sources: Sequence[Source],
    stopped: Stopped,
    sleep: Callable[[float], None],
    noting: Sequence[Noting] = (),
    may_look: MayLook | None = None,
) -> int:
    """Draw, wait, draw again. Left only by an exception.

    **The first draw must work.** If it fails, the error leaves here and the
    command ends with exit 1, as it does without ``--watch``: most likely
    nothing will ever be drawn (a newer database, a file that is no
    database). **A later draw that fails is said on the screen and tried
    again at the next tick** (decision 69): a watch runs beside a worker,
    and "database is locked" for one tick is that worker writing, not a
    reason to end a screen somebody left open.
    """
    terminal = out.isatty()
    drawn = False
    while True:
        try:
            lines = _screen(args, settings, sources, stopped, noting, may_look)
        except StorageError as exc:
            if not drawn:
                raise
            lines = [
                f"VANTHOR status: not drawn at {budget_cli.now():%Y-%m-%d %H:%M:%S} UTC",
                terminal_safe(f"error: {exc.message}"),
                "Nothing was changed. It is tried again at the next draw.",
            ]
        drawn = True
        if terminal:
            out.write(_CLEAR)
        for line in lines:
            print(line, file=out)
        print(
            f"\nevery {args.watch} s, drawn again at "
            f"{budget_cli.now() + timedelta(seconds=args.watch):%H:%M:%S} UTC. Ctrl-C ends.",
            file=out,
        )
        out.flush()
        sleep(args.watch)


# ---------------------------------------------------------------- inbox
def _inbox(
    args: argparse.Namespace,
    settings: Settings,
    out: TextIO,
    err: TextIO,
    sources: Sequence[Source],
) -> int:
    if not 1 <= args.limit <= MAX_INBOX_LIMIT:
        print(f"error: --limit must be between 1 and {MAX_INBOX_LIMIT}", file=err)
        return EXIT_USAGE
    path, scope = settings.database_path(), settings.scope()
    now = budget_cli.now()
    _known_version(path)
    budget = read_status(path, scope, now=now)
    items = _waiting(path, scope, sources, budget, args.limit)
    failed_total = (
        read_store(path).overview(scope, now=now).count("failed") if has_agent_tables(path) else 0
    )
    listed = sum(item.kind == "task.failed" for item in items)
    more = max(0, failed_total - listed)
    if args.json:
        document = {
            "user_id": scope.user_id,
            "workspace_id": scope.workspace_id,
            "database": str(path),
            "count": len(items) + more,
            "failed_tasks_not_listed": more,
            "items": [_waiting_json(item) for item in items],
            "not_built": {key: text for key, text in NOT_BUILT if key == "approvals"},
        }
        print(json.dumps(document, indent=2), file=out)
        return EXIT_OK
    print(terminal_safe(f"[INBOX] Database: {path} ({scope})"), file=err)
    if not items:
        print("Nothing waits for you.", file=out)
    for item in items:
        since = "" if item.since is None else f"  since {item.since:%Y-%m-%d %H:%M} UTC"
        detail = f"  ({_clipped(item.detail)})" if item.detail else ""
        print(terminal_safe(f"{item.what}: {item.id}{detail}{since}"), file=out)
        print(terminal_safe(f"    look:    {item.show}"), file=out)
        for answer in item.answers:
            print(terminal_safe(f"    answer:  {answer}"), file=out)
    if more:
        print(
            f"And {more} more failed task(s): `vanthor agents tasks --status failed` lists them.",
            file=out,
        )
    if items:
        print(
            "Nothing is decided here: each command above asks its own question, and a gate "
            "with a hash still needs the hash its `show` prints.",
            file=out,
        )
    print(
        f"Not built yet: {NOT_BUILT[0][1]}. Until then a tool that needs approval is "
        "declined in a background run, and nothing of that waits here.",
        file=out,
    )
    return EXIT_OK
