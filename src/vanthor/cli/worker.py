"""``vanthor agents run-due`` and ``agents work``: the worker that runs
queued tasks (ADR-0020).

A background agent, in VANTHOR, is not a process that stays up. It is a
queue in the database and this command, which a person starts in the
foreground or hands to cron or Task Scheduler. Each time it is started it
takes back the tasks of workers that died, queues what the schedules owe,
runs the tasks that are due, one after the other, and exits. It opens no
socket and leaves nothing running.

``agents work`` is the same start in a loop, for a person who would rather
leave a terminal open than write a crontab line. It is still a foreground
command: it ends on Ctrl-C and when the stop file appears, and nothing
starts it again.

Nobody is at the terminal when it runs, and nothing here assumes that
somebody is. So every control of an interactive run applies, and the ones
that would ask a person fail closed:

* **Nothing starts without its agent.** A task runs only for an agent a
  person registered and has not disabled, with that agent's stored limits
  and only the tools it was given.
* **The workspace policy decides every tool call**, exactly as in
  ``vanthor run``. An agent's tool list only narrows what the policy allows.
* **An approval is never asked for here**, not even when the command happens
  to be started from a terminal: a task must not behave differently under
  cron. A tool that needs approval runs only if the operator approved it for
  this agent beforehand, and is declined otherwise
  (:class:`BackgroundApprover`).
* **The audit log is always on.** Every policy decision of a background run
  is recorded, and so is every claim and every end of a task.
* **The workspace's budget admits the run**, and its own limits bound it.
* **The stop file is checked before every claim**, and by the run before
  every step. While it exists nothing is claimed, so nothing is lost.

How a task is kept from running twice or vanishing is in
:mod:`vanthor.memory.agents`: the claim, its lease and its token. This module
is the worker's side of it. :class:`LeaseKeeper` extends the claim while the
run goes on, and ends the run when the claim turns out to be lost.

The moment between the end of a run and the write that records it is the
one where a finished run can still be lost. So the claim is kept alive until
that write is done, the write is tried again when the database is busy, and
a Ctrl-C that arrives in between waits for it (:func:`_record_outcome`).
"""

from __future__ import annotations

import argparse
import json
import re
import secrets
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Protocol, TextIO

from pydantic import ValidationError

from vanthor.agents.delegation import delegate_tool
from vanthor.application import Keep, TaskContext, Turn, TurnParts, run_turn_sync
from vanthor.cli import budget as budget_cli
from vanthor.cli import effects as effects_cli
from vanthor.cli import forge_run, runlog, security, turns
from vanthor.cli.interrupt import (
    EXIT_INTERRUPTED,
    INTERRUPT_SOURCE,
    InterruptHandler,
    StopRequest,
    handling_interrupts,
)
from vanthor.config.settings import Settings
from vanthor.context.builder import ContextBuilder, agent_system_prompt
from vanthor.core.errors import ConfigurationError, StorageError, ToolRegistrationError
from vanthor.gateway.accounting import PriceTable, format_money
from vanthor.gateway.provider import ModelProvider
from vanthor.gateway.routing import candidate_models
from vanthor.memory import AuditLog, Retriever
from vanthor.memory.agents import (
    AGENT_BUDGET_CODE,
    BUDGET_CODE,
    BUILTIN_ORIGIN,
    COMPLETED,
    DEFAULT_LEASE_SECONDS,
    DEFAULT_RETRY_DELAY_SECONDS,
    HANDED_BACK_TOO_OFTEN,
    MAX_ERROR_CHARS,
    MAX_LEASE_SECONDS,
    MAX_RESULT_CHARS,
    MIN_LEASE_SECONDS,
    STOPPED_CODE,
    TREE_CANCELLED,
    AgentConfig,
    AgentRecord,
    Claim,
    Finished,
    Fired,
    TaskOutcome,
    TaskQueue,
    TaskRecord,
    TriggerNotice,
)
from vanthor.memory.audit import arguments_digest
from vanthor.memory.delegated import DelegatedResult, prepared
from vanthor.memory.delegation import (
    DELEGATE_TOOL,
    MAX_DELEGATION_DEPTH,
    DelegationRecord,
    narrowed_by_tree,
)
from vanthor.memory.effects import EFFECT_UNKNOWN
from vanthor.memory.proposals import proposal_text
from vanthor.memory.schedules import ScheduleStore
from vanthor.memory.sqlite import recover
from vanthor.memory.sqlite_agents import SQLiteAgentStore, has_agent_tables
from vanthor.memory.sqlite_delegation import SQLiteDelegationStore
from vanthor.memory.sqlite_schedules import SQLiteScheduleStore
from vanthor.memory.sqlite_usage import read_agent_periods
from vanthor.memory.store import Scope
from vanthor.memory.usage import AgentAllowance, AgentSpending, PeriodStatus, SpendingLedger
from vanthor.memory.verification import for_checking
from vanthor.observability.events import ConsoleSink, EventBus, JsonlSink, terminal_safe
from vanthor.runtime.agent import AgentRuntime
from vanthor.runtime.execution import CancellationToken, Execution, ExecutionLimits
from vanthor.security.execution import ExecutionPolicy
from vanthor.security.policy import (
    NON_INTERACTIVE,
    PREAPPROVED,
    ApprovalRequest,
    ApprovalResponse,
    PermissionPolicy,
)
from vanthor.security.secrets import SecretBroker, redactor
from vanthor.tools.registry import ToolRegistry

EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2
DEFAULT_MAX_TASKS = 10
MAX_TASKS = 1000
# Why a run was cancelled, when its worker lost the claim while it ran.
LEASE_LOST_SOURCE = "lease_lost"
# How often a claim is extended, as a part of its length. A third leaves
# room for two missed beats (a busy database, a slow disk) before the lease
# runs out under a worker that is alive.
HEARTBEATS_PER_LEASE = 3
# How many beats in a row may fail before the claim counts as lost. As many
# as a lease has: after that long without one extension the lease has run
# out, whatever the reason the database gave.
MAX_FAILED_BEATS = HEARTBEATS_PER_LEASE
# How long to wait before each further try to record a run's outcome when
# the database refuses the write. Each try also waits the database's own
# busy timeout, so this is about 45 seconds in all, well inside a lease that
# is still being extended.
FINISH_RETRY_SECONDS: tuple[float, ...] = (0.5, 1.0, 2.0, 4.0, 8.0)
# What a task is reported as when its run ended and the outcome could not be
# written. Not a task status: the task is still ``running`` in the database.
UNREPORTED = "unreported"
# What a task is reported as when its run delegated (ADR-0021): the run is
# over, the task is back in the queue and waits for what it delegated. Not a
# task status, and not a failure: the start's exit code does not count it.
DELEGATED = "delegated"
# Why a delegated task did not run: its stored ceiling can't be read. It
# fails, it is never run without one.
INVALID_AUTHORITY = "invalid_authority"
# Why a delegated task did not run: the stored row that says who delegated
# it, or the record of an agent above it, can't be read. It fails: a task
# nobody can start must not wait in the queue for ever, with its parent
# waiting for it.
INVALID_DELEGATION = "invalid_delegation"
# Why a delegated task did not run: since it was queued, a person took the
# agent it is for out of the list of the agent that asked, or took the
# ``delegate`` tool from that agent. The right to ask was withdrawn, so
# what was asked is not done.
DELEGATION_REVOKED = "delegation_revoked"
# Why a task that checks another's answer did not run: there is no answer
# to check any more (the task it checks was removed, or its row was changed).
# A check with nothing to read gives no verdict, and is not run for one.
NOTHING_TO_CHECK = "nothing_to_check"
# Why a task did not run: its agent names a tool this worker does not have.
# Either an enabled plugin provides it and a worker loads no plugin
# (ADR-0030, and its amendment), or it is no tool of the workspace any more
# (its plugin was disabled or removed). A tool the policy does not grant is
# neither: the run has it, and each call is refused there. A run without the
# tool would end as completed with an answer made without what the agent was
# configured to use, and nothing would say so. It fails instead, for good:
# the next attempt would meet the same worker. A person makes the tool
# available, runs the work in the foreground, or takes the tool from the
# agent, and retries.
TOOL_UNAVAILABLE = "tool_unavailable"
# A hand-back for one of these would meet every other task of this start too.
_HALTING_CODES = frozenset({BUDGET_CODE, STOPPED_CODE})
# ``agents work``: how long the loop waits between two looks, and the bounds
# of that. A second is as often as it is worth asking a database on a disk.
DEFAULT_POLL_SECONDS = 30.0
MIN_POLL_SECONDS = 1.0
MAX_POLL_SECONDS = 3600.0
MAX_ROUNDS = 1_000_000
# The wait between two looks is made in pieces this long, and the stop file
# is asked before each. So `vanthor stop` ends an idle loop within this
# long, and so does Ctrl-C on a platform where a wait can't be interrupted.
IDLE_SLICE_SECONDS = 0.5


class RunUnavailable(Exception):
    """A task's run can't be set up. Nothing was claimed and nothing ran."""


class AgentOverBudget(RunUnavailable):
    """The agent's own budget has no room now (ADR-0020, slice 4). Nothing
    was claimed: the agent's tasks wait for the day or the month to end, or
    for a person to raise the budget. Nothing is wrong with the agent."""


class TreeUnavailable(RunUnavailable):
    """A delegated task can't start for a reason of the *tree* it is in
    (ADR-0021): an agent above it is switched off or gone, or the agent
    that pays for it has no room. Nothing was claimed and the task waits.
    It says nothing about the task's own agent, whose other tasks go on."""


class TreeSwitchedOff(TreeUnavailable):
    """The reason is a switch a person turned: an agent above the task, or
    the agent that pays for it, is disabled (ADR-0021, section 15.5). The
    task waits like any task of a disabled agent, which is not due and is
    no problem of the start: it is said, and the exit code is not 1."""


class SpecialistOverBudget(AgentOverBudget):
    """A delegated task's own agent has no room in *its own* budget
    (ADR-0021, section 15.4: a delegated run is counted against the agent
    that pays and the agent that runs it). That is a matter of the agent,
    not of the tree: none of its tasks would be admitted."""


class _NothingToCheck(Exception):
    """A task that checks an answer, and there is no answer to check."""


class _Revoked(Exception):
    """A delegated task whose delegation a person has withdrawn since."""


@dataclass(frozen=True)
class RunParts:
    """Everything one run needs that the ``run`` command already knows how
    to build: the provider and the workspace's controls. Built by
    ``cli/main.py``, once per task, so that a task meets the policy, the
    budget in force at startup. Workers omit plugins (ADR-0030)."""

    provider: ModelProvider
    model: str
    prices: PriceTable
    registry: ToolRegistry
    policy: PermissionPolicy
    audit: AuditLog
    audit_key: bytes | None
    broker: SecretBroker | None
    spending: SpendingLedger | None
    knowledge: Retriever | None
    # The strings that must not be in anything this run stores about itself
    # (its event log, its answer): asked when something is about to be
    # stored. No default: whoever builds a run has to say.
    stored_text_secrets: Callable[[], frozenset[str]]
    # The tools of the workspace's enabled plugins that ``registry`` does
    # not have (ADR-0030: a worker loads no plugin). A task whose agent
    # names one is not run without it: see ``TOOL_UNAVAILABLE``.
    withheld_tools: frozenset[str] = frozenset()


# Why nothing may start, or None. Built by ``cli/main.py`` over the stop
# file: this module is handed the question, never the path.
StopReason = Callable[[], str | None]


class OpenRun(Protocol):
    """``agent_budget``: the agent this run is for has a budget of its own,
    so the run needs the spending ledger and a price for every model that
    may answer it, whether or not the workspace has a budget."""

    def __call__(
        self, settings: Settings, err: TextIO, *, announce: bool, agent_budget: bool = False
    ) -> RunParts: ...


class BackgroundApprover:
    """The approver of a run nobody is watching.

    It never asks. A tool the operator approved for this agent beforehand is
    approved, and recorded as ``preapproved``. Everything else is declined
    and recorded as ``non_interactive``: the tool call fails, the model is
    told so, and the run goes on within its limits.

    An approval is for a tool *from where it came from when it was given*:
    a plugin, or the built-in tools. ``origins`` is what was stored with the
    approval. A tool of the approved name that now comes from somewhere else
    (a plugin enabled since then brings one) is a different tool, and is
    declined. So is a tool with no origin stored.
    """

    def __init__(
        self, preapproved: Iterable[str] = (), origins: Mapping[str, str] | None = None
    ) -> None:
        self._preapproved = frozenset(preapproved)
        self._origins = dict(origins or {})

    async def request(self, request: ApprovalRequest) -> ApprovalResponse:
        origin = request.plugin or BUILTIN_ORIGIN
        if (
            request.tool_name in self._preapproved
            and self._origins.get(request.tool_name) == origin
            # Not an approval to run a tool again after a call of it ended
            # without an answer (ADR-0031): that takes a person, and here
            # there is none.
            and not request.unknown_outcome
        ):
            return ApprovalResponse(approved=True, method=PREAPPROVED)
        return ApprovalResponse(approved=False, method=NON_INTERACTIVE)


class LeaseKeeper:
    """Extends a claim while its run goes on, from a thread of its own.

    A thread and not a task on the run's event loop: a tool that blocks the
    loop must not make a living worker look dead. The other direction is
    covered by the store, which never extends a claim past its agent's time
    limit plus a grace period, so a worker that hangs forever does lose the
    task.

    When the store says the claim is no longer this worker's, the run is
    interrupted at once: whatever it would still do, it would do to a task
    that belongs to someone else now. A beat that fails (the database was
    busy) is tried again at the next one. ``MAX_FAILED_BEATS`` failures in a
    row are a lost claim too: by then a whole lease has gone by without an
    extension, so the task may already be someone else's.

    The keeper goes on until :meth:`stop`, which the worker calls once the
    run's outcome is recorded, not when the run ends: the claim has to live
    as long as the write that ends it may take.
    """

    def __init__(
        self,
        queue: TaskQueue,
        scope: Scope,
        claim: Claim,
        token: CancellationToken,
        *,
        lease_seconds: float,
        interval_seconds: float | None = None,
    ) -> None:
        self._queue = queue
        self._scope = scope
        self._claim = claim
        self._token = token
        self._lease = lease_seconds
        self._interval = (
            lease_seconds / HEARTBEATS_PER_LEASE if interval_seconds is None else interval_seconds
        )
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._beat, name="vanthor-lease", daemon=True)
        self.lost = False

    def __enter__(self) -> LeaseKeeper:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()
        # A beat in flight is over within the database's busy timeout.
        self._thread.join(timeout=30)

    def stop(self) -> None:
        """No further beats. A beat in flight still ends by itself."""
        self._done.set()

    def _beat(self) -> None:
        failed = 0
        while not self._done.wait(self._interval):
            try:
                held = self._queue.heartbeat(
                    self._scope,
                    self._claim.task.id,
                    self._claim.lease_token,
                    lease_seconds=self._lease,
                )
            except StorageError:
                failed += 1
                if failed < MAX_FAILED_BEATS:
                    continue
                held = False
            else:
                failed = 0
            if held:
                continue
            if self._done.is_set():
                # The worker ended the claim itself while this beat was on
                # its way: that is not a claim lost.
                return
            self.lost = True
            self._token.interrupt(
                "this worker no longer holds the task's lease", source=LEASE_LOST_SOURCE
            )
            return


def open_store(path: Path) -> SQLiteAgentStore:
    """The one place the CLI chooses the agent and queue backend."""
    return SQLiteAgentStore(path)


def open_schedule_store(path: Path) -> SQLiteScheduleStore:
    """The one place the CLI chooses the schedule backend."""
    return SQLiteScheduleStore(path)


def open_delegations(path: Path) -> SQLiteDelegationStore:
    """The one place the CLI chooses the delegation backend (ADR-0021)."""
    return SQLiteDelegationStore(path)


def read_delegations(path: Path) -> SQLiteDelegationStore:
    """The delegations, for a command that only looks: see :func:`read_store`."""
    return SQLiteDelegationStore(path, read_only=True)


def read_store(path: Path) -> SQLiteAgentStore:
    """The agents and the queue, for a command that only looks. It creates
    nothing, migrates nothing and can't write: an older database is read at
    the schema version it has (ADR-0020, section 11.7)."""
    return SQLiteAgentStore(path, read_only=True)


def read_schedule_store(path: Path) -> SQLiteScheduleStore:
    """The schedules, for a command that only looks: see :func:`read_store`."""
    return SQLiteScheduleStore(path, read_only=True)


def add_parser(actions: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    due = actions.add_parser(
        "run-due",
        help="queue what the schedules owe, run the tasks that are due, one after the other, "
        "and exit. Asks nothing: made to be started by cron or Task Scheduler",
    )
    work = actions.add_parser(
        "work",
        help="do what run-due does, again and again, in the foreground, until Ctrl-C or "
        "`vanthor stop`. Asks nothing. Not a service: it ends with its terminal",
    )
    work.add_argument(
        "--poll",
        type=float,
        default=DEFAULT_POLL_SECONDS,
        metavar="S",
        help=f"seconds between two looks for work (default {DEFAULT_POLL_SECONDS:g})",
    )
    work.add_argument(
        "--max-rounds",
        type=int,
        metavar="N",
        help="exit after N looks (default: go on until stopped)",
    )
    for parser in (due, work):
        _add_worker_options(parser)


def _add_worker_options(due: argparse.ArgumentParser) -> None:
    due.add_argument("--agent", metavar="ID", help="only this agent's tasks and schedules")
    due.add_argument(
        "--max-tasks",
        type=int,
        default=DEFAULT_MAX_TASKS,
        metavar="N",
        help=f"stop after N tasks (default {DEFAULT_MAX_TASKS}): the rest wait for the next "
        "start, or the next look",
    )
    due.add_argument(
        "--lease-seconds",
        type=float,
        default=DEFAULT_LEASE_SECONDS,
        metavar="S",
        help="how long a claimed task belongs to this worker without a sign of life "
        f"(default {DEFAULT_LEASE_SECONDS:g}). A worker that dies is noticed after this long",
    )
    due.add_argument(
        "--retry-delay",
        type=float,
        default=DEFAULT_RETRY_DELAY_SECONDS,
        metavar="S",
        help="how long a task waits before it is tried again, after it was handed back or "
        f"when it has attempts left (default {DEFAULT_RETRY_DELAY_SECONDS:g}). Twice as long "
        "after every further time",
    )
    due.add_argument("--events-file", type=Path, help="also write JSONL events to this file")
    due.add_argument("--quiet", action="store_true", help="print only the summary")
    due.add_argument("--json", action="store_true", help="print a JSON summary")


@dataclass
class _Report:
    worker: str
    tasks: list[dict[str, object]] = field(default_factory=list)
    recovered: list[dict[str, object]] = field(default_factory=list)
    # The tasks that schedules queued in this start.
    fired: list[dict[str, object]] = field(default_factory=list)
    # What the look had to say about single schedules (each is a problem too).
    notices: list[dict[str, object]] = field(default_factory=list)
    # The tasks that triggers queued when a task ended in this start, and
    # the triggers that were due and queued nothing.
    triggered: list[dict[str, object]] = field(default_factory=list)
    trigger_notices: list[dict[str, object]] = field(default_factory=list)
    # The agents that were passed over because their own budget has no room.
    over_budget: list[dict[str, object]] = field(default_factory=list)
    # Delegated tasks that wait because an agent above them is switched off
    # (ADR-0021, section 15.5). Not a problem: a person turned that switch.
    held: list[dict[str, object]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    # What a worker that loops has already said about agents it passed over
    # for their budget. One set for all its looks: the same sentence is a
    # problem once, not at every poll.
    said: set[str] = field(default_factory=set)
    # The message of the last run's error, for a line that explains it.
    last_error: str = ""
    # For a last run that an agent's budget refused: which agent's, as the
    # reservation said ("" when it did not say).
    last_refused: str = ""
    interrupted: bool = False
    # True: nothing more is claimed in this start (``problems`` says why).
    halted: bool = False
    # True: the stop file is why this start claimed nothing.
    stopped: bool = False

    @property
    def failed(self) -> bool:
        return (
            bool(self.problems)
            or any(
                task["status"] not in {COMPLETED, DELEGATED}
                # A run that completed, and whose task was cancelled instead
                # of queued again because nobody waits for it any more, did
                # not fail (ADR-0021, "Review fixes (slice 2)").
                and not (task["status"] == "cancelled" and task["state"] == COMPLETED)
                for task in self.tasks
            )
            # A task that was taken back and has no attempts left has failed,
            # in this start, even though this worker never ran it.
            or any(task["status"] == "failed" for task in self.recovered)
        )

    @property
    def idle(self) -> bool:
        """Nothing happened in this start, so there is nothing to say."""
        return not (self.tasks or self.recovered or self.fired or self.problems or self.held)


def _usable(args: argparse.Namespace, settings: Settings, err: TextIO) -> bool:
    """Whether the options both worker commands share can be used. Says why not."""
    if not 1 <= args.max_tasks <= MAX_TASKS:
        print(f"error: --max-tasks must be between 1 and {MAX_TASKS}", file=err)
        return False
    if not MIN_LEASE_SECONDS <= args.lease_seconds <= MAX_LEASE_SECONDS:
        print(
            f"error: --lease-seconds must be between {MIN_LEASE_SECONDS:g} and "
            f"{MAX_LEASE_SECONDS:g}",
            file=err,
        )
        return False
    if not 0 <= args.retry_delay <= 7 * 24 * 3600:
        print("error: --retry-delay must be between 0 seconds and 7 days", file=err)
        return False
    if args.events_file is not None:
        # Before the first look (Phase 1, B08): a record that can't be
        # written is a usage error, not tasks that ran without one.
        unwritable = runlog.events_file_refusal(args.events_file)
        if unwritable:
            print(terminal_safe(f"error: {unwritable}: nothing was claimed"), file=err)
            return False
    if args.agent is not None:
        path, scope = settings.database_path(), settings.scope()
        # The worker writes, so it repairs what a writer that stopped
        # mid-write left, before its first look (ADR-0024, decision 63).
        recover(path)
        # A look: a mistyped name must not bring an older database up to date.
        queue = read_store(path) if has_agent_tables(path) else None
        if queue is None or queue.get_agent(scope, args.agent) is None:
            # A name that is not an agent is a mistake in the command (a typo
            # in a crontab), not an empty queue: "nothing is due" would hide it.
            print(terminal_safe(f"error: there is no agent {args.agent} for {scope}"), file=err)
            return False
    return True


def _sayer(args: argparse.Namespace, err: TextIO) -> Callable[[str], None]:
    verbose = not args.quiet and not args.json

    def say(text: str) -> None:
        if verbose:
            print(terminal_safe(f"[WORKER] {text}"), file=err)

    return say


def run_due(
    args: argparse.Namespace,
    settings: Settings,
    out: TextIO,
    err: TextIO,
    *,
    open_run: OpenRun,
    stop_reason: Callable[[], str | None],
) -> int:
    if not _usable(args, settings, err):
        return EXIT_USAGE
    report = _Report(worker=f"wrk_{secrets.token_hex(6)}")
    _start(args, settings, report, _sayer(args, err), err, open_run, stop_reason)
    _summarize(args, settings.scope(), report, out, err)
    if report.interrupted:
        return EXIT_INTERRUPTED
    return EXIT_FAILED if report.failed else EXIT_OK


def work(
    args: argparse.Namespace,
    settings: Settings,
    out: TextIO,
    err: TextIO,
    *,
    open_run: OpenRun,
    stop_reason: Callable[[], str | None],
) -> int:
    """``agents work``: ``run-due``, again and again, until someone ends it.

    The same code with a loop around it, and nothing more: every look is a
    whole start of ``run-due`` (the stop file, the recovery of dead workers'
    tasks, the schedules, then the due tasks), built from scratch, so a
    task meets the policy and the agents as they are when it starts, not as
    they were when the loop began. It runs in the foreground and holds no
    lock, no connection and no claim while it waits.

    It ends, without leaving anything claimed:

    * on Ctrl-C (SIGTERM, Ctrl-Break). Between two tasks the loop just ends.
      During a task the run is cancelled and its outcome recorded first,
      exactly as ``run-due`` does. Exit code 130 either way.
    * when the stop file appears: before a look, or within half a second
      while it waits. Exit code 1, as for a ``run-due`` the stop file held.
    * after ``--max-rounds`` looks.
    """
    if not _usable(args, settings, err):
        return EXIT_USAGE
    if not MIN_POLL_SECONDS <= args.poll <= MAX_POLL_SECONDS:
        print(
            f"error: --poll must be between {MIN_POLL_SECONDS:g} and {MAX_POLL_SECONDS:g} seconds",
            file=err,
        )
        return EXIT_USAGE
    if args.max_rounds is not None and not 1 <= args.max_rounds <= MAX_ROUNDS:
        print(f"error: --max-rounds must be between 1 and {MAX_ROUNDS}", file=err)
        return EXIT_USAGE
    scope, say = settings.scope(), _sayer(args, err)
    worker = f"wrk_{secrets.token_hex(6)}"
    request = StopRequest(err, announce=not args.quiet and not args.json)
    say(
        f"Worker {worker} looks for work for {scope} every {args.poll:g} s. "
        "Ctrl-C or `vanthor stop` ends it"
    )
    rounds, failed, interrupted, stopped = 0, False, False, None
    # An agent that is over its budget stays over it for hours. It is said
    # (and makes the worker's exit code 1) when it is first seen and when
    # what there is to say changes, not once per look.
    said: set[str] = set()
    with handling_interrupts(request):
        while True:
            rounds += 1
            report = _Report(worker=worker, said=said)
            _start(
                args,
                settings,
                report,
                say,
                err,
                open_run,
                stop_reason,
                lambda: request.requested,
            )
            if not report.idle:
                _summarize(args, scope, report, out, err, one_line=True)
            failed = failed or report.failed
            if report.interrupted or request.requested:
                interrupted = True
                break
            if report.stopped:
                stopped = "the stop file"
                break
            if args.max_rounds is not None and rounds >= args.max_rounds:
                break
            stopped = _idle(args.poll, request, stop_reason)
            if stopped is not None:
                print(indented(f"error: the worker stopped: {stopped}", "       "), file=err)
                break
            if request.requested:
                interrupted = True
                break
    ending = "interrupted" if interrupted else "stopped" if stopped is not None else "done"
    if args.json:
        shown = {"worker": worker, "rounds": rounds, "ended": ending, "failed": failed}
        print(json.dumps(shown), file=out)
    else:
        print(terminal_safe(f"Worker {worker} ended ({ending}) after {rounds} look(s)."), file=out)
    if interrupted:
        return EXIT_INTERRUPTED
    return EXIT_FAILED if failed or stopped is not None else EXIT_OK


def _idle(
    seconds: float, request: StopRequest, stop_reason: Callable[[], str | None]
) -> str | None:
    """Wait for the next look. Returns why nothing may start, if the stop
    file appears meanwhile, and returns early when a stop was requested.

    The wait is counted in the pieces that were asked for, not read off a
    clock: nothing here depends on how long a piece really took, and a test
    that replaces the waiting replaces all of the time there is.
    """
    remaining = seconds
    while remaining > 0:
        stopped = stop_reason()
        if stopped is not None:
            return stopped
        piece = min(remaining, IDLE_SLICE_SECONDS)
        if request.wait(piece):
            return None
        remaining -= piece
    return None


def _start(
    args: argparse.Namespace,
    settings: Settings,
    report: _Report,
    say: Callable[[str], None],
    err: TextIO,
    open_run: OpenRun,
    stop_reason: Callable[[], str | None],
    interrupted: Callable[[], bool] = lambda: False,
) -> None:
    """One start of the worker: everything ``run-due`` does before its summary."""
    path, scope = settings.database_path(), settings.scope()
    # A writer that stopped mid-write (a crash, a power cut) left a journal
    # that a look can't play back, since a look opens the file for reading
    # only (ADR-0024, decision 63). The worker is a command that writes, and
    # the one that runs with nobody there, so it lets SQLite repair the file
    # before it looks. It creates nothing: without a journal it does nothing.
    recover(path)
    # Looking for work must not create a database: with none there is no
    # agent, so there is nothing to do.
    if not has_agent_tables(path):
        # The stop file is reported whether or not there is work it stops.
        stopped = stop_reason()
        if stopped is not None:
            report.stopped = True
            report.problems.append(f"nothing was claimed: {stopped}")
        return
    try:
        _work(
            args,
            settings,
            scope,
            open_store(path),
            open_schedule_store(path),
            report,
            say,
            err,
            open_run,
            stop_reason,
            interrupted,
        )
    except StorageError as exc:
        report.problems.append(exc.message)


def _work(
    args: argparse.Namespace,
    settings: Settings,
    scope: Scope,
    queue: SQLiteAgentStore,
    schedules: ScheduleStore,
    report: _Report,
    say: Callable[[str], None],
    err: TextIO,
    open_run: OpenRun,
    stop_reason: Callable[[], str | None],
    interrupted: Callable[[], bool],
) -> None:
    verbose = not args.quiet and not args.json
    # Agents whose runs could not be set up in this start. Their tasks stay
    # queued and are passed over: one agent that is misconfigured must not
    # keep the others' tasks from running.
    skipped: set[str] = set()
    # Single tasks that could not start for a reason of their own: a
    # delegated task whose tree holds it (an agent above it is switched
    # off, the agent that pays has no room). Only that task is passed over.
    # Its agent's other tasks have nothing to do with it (ADR-0021,
    # section 14: before, one such task at the head of a specialist's queue
    # held all of the specialist's work, at every start).
    skipped_tasks: set[str] = set()
    # Agents found without room in their budget for work delegated on their
    # behalf, so that the next task they pay for is not claimed to find out.
    no_room: dict[str, str] = {}
    # Tasks that were due and for whose agent no run could be set up at all
    # (not a budget, not a switch: its provider can't be built). Told to
    # Forge's settling, which ends a *review* that would otherwise wait for
    # such a task for ever (ADR-0022, section 18.12, M3). Nothing else is
    # done with them here: they stay queued.
    unopened: set[str] = set()
    # A claim that is lost to another worker is not a task run, so the loop
    # is bounded on its own, not only by the tasks it runs.
    lost_claims, most_lost_claims = 0, args.max_tasks * 3 + 10
    delegations = open_delegations(settings.database_path())
    while len(report.tasks) < args.max_tasks and not report.interrupted and not report.halted:
        stopped = stop_reason()
        if stopped is not None:
            # Before anything is claimed or queued: what is queued stays
            # queued, and what a schedule owes stays owed.
            report.stopped = True
            report.problems.append(f"nothing was claimed: {stopped}")
            return
        if interrupted():
            # A Ctrl-C between two tasks of a worker that loops.
            report.interrupted = True
            return
        for lost in queue.recover_expired(scope):
            what = (
                "back in the queue"
                if lost.requeued
                else f"cancelled, not queued again: {_orphan_text(lost.orphaned)}"
                if lost.orphaned
                else "failed, not queued again: a tool call of its run has no known outcome. "
                f"`vanthor agents task {lost.task.id}` shows it"
                if lost.task.error_code == EFFECT_UNKNOWN
                else "failed: it has no attempts left"
            )
            say(
                f"Task {lost.task.id} of agent {lost.task.agent_id} was taken back from worker "
                f"{lost.worker}, whose lease ran out ({what})"
            )
            taken: dict[str, object] = {
                "task": lost.task.id,
                "agent": lost.task.agent_id,
                "status": lost.task.status,
            }
            report.recovered.append(taken)
            _report_below(say, taken, lost.task.id, lost.abandoned, lost.left_running)
            _report_triggers(report, say, lost.fired, lost.trigger_notices)
        # An engineering assignment (ADR-0022) whose stage's task is over,
        # however it ended (a run this worker recorded, a lease that ran
        # out above, a person's cancel), is moved on by its own store.
        forge_run.settle_stages(settings, scope, say, unopened=frozenset(unopened))
        # What the schedules owe becomes tasks before the queue is looked
        # at, so a firing that is due runs in the start that notices it.
        look = schedules.fire_due(scope, agent_id=args.agent)
        for notice in look.notices:
            # A schedule that could not be fired, was realigned or was
            # switched off. The look went on with the others, and goes on
            # to the queue below: one schedule does not hold the workspace's
            # work. It is a problem all the same, so the start exits with 1.
            # (Said once per start: a row that does not parse is met again
            # by every look of this loop.)
            if notice.message not in report.problems:
                report.problems.append(notice.message)
                report.notices.append(
                    {"schedule": notice.schedule_id, "kind": notice.kind, "message": notice.message}
                )
        for firing in look.firings:
            missed = (
                f" ({firing.missed} earlier firing(s) went by and get no task of their own)"
                if firing.missed
                else ""
            )
            say(
                f"Schedule {firing.schedule_id} queued task {firing.task.id} for agent "
                f"{firing.agent_id}, for {firing.scheduled_for:%Y-%m-%d %H:%M} UTC{missed}"
            )
            report.fired.append(
                {
                    "schedule": firing.schedule_id,
                    "task": firing.task.id,
                    "agent": firing.agent_id,
                    "scheduled_for": firing.scheduled_for.isoformat(),
                    "missed": firing.missed,
                }
            )
        due = queue.next_due(
            scope, agent_id=args.agent, skip_agents=skipped, skip_tasks=skipped_tasks
        )
        if due is None:
            return
        agent = queue.get_agent(scope, due.agent_id)
        claim: Claim | None = None
        origin: DelegationRecord | None = None
        if agent is not None and agent.status == "enabled":
            try:
                # Whose budget this task's run is counted against: the
                # agent's own, or for a delegated task the budget of the
                # agent its tree began with (ADR-0021).
                try:
                    origin, _above = _lineage(queue, delegations, scope, due.id)
                except (StorageError, _Revoked):
                    # The task can't be run as it is stored, and waiting
                    # does not mend it. It is claimed like any other, and
                    # the run's own setup, which reads the same rows again,
                    # fails it: a task that is only passed over stays
                    # queued for ever, and so does the task that waits for
                    # it.
                    origin = None
                if origin is not None and origin.payer_agent_id in no_room:
                    raise AgentOverBudget(no_room[origin.payer_agent_id])
                billed = _billed(queue, scope, agent, origin)
                # A delegated run is counted against two agents: the one
                # that pays (``billed``) and the one that runs it, if that
                # is another (ADR-0021, section 15.4).
                also = agent if origin is not None and billed.id != agent.id else None
                # First what costs nothing: an agent whose budget has no
                # room is passed over before a provider is built or
                # anything is opened for it.
                _look_at_budget(settings, scope, billed)
                if also is not None:
                    try:
                        _look_at_budget(settings, scope, also)
                    except AgentOverBudget as exc:
                        raise SpecialistOverBudget(str(exc)) from exc
                opened = open_run(
                    _agent_settings(settings, agent),
                    err,
                    announce=verbose,
                    agent_budget=_allowance(billed).limited
                    or (also is not None and _allowance(also).limited),
                )
                parts = (
                    _for_agent(opened, scope, billed)
                    if also is None
                    else _for_agent(opened, scope, billed, also=also)
                )
            except StorageError as exc:
                # The payer's record or a budget can't be read. Nothing was
                # claimed. For a delegated task that is a matter of its
                # tree, and only the task is passed over. Otherwise one bad
                # row holds its own agent's tasks for this start, and not
                # the queue.
                if origin is not None:
                    skipped_tasks.add(due.id)
                else:
                    skipped.add(agent.id)
                report.problems.append(
                    f"task {due.id} of agent {agent.id} was not started and is still "
                    f"queued: {exc.message}"
                )
                continue
            except RunUnavailable as exc:
                # Nothing was claimed, so the agent's tasks are still queued,
                # untouched. The same problem would meet its next task, so
                # the agent is passed over for the rest of this start. The
                # other agents go on, and the exit code still says that
                # something was not started.
                security.close_plugin_hosts()
                if isinstance(exc, TreeSwitchedOff):
                    # A person switched off an agent this task was
                    # delegated for. It waits, like the tasks of a disabled
                    # agent, which are not due. Said once, and not a
                    # problem: the start does not exit with 1 for it.
                    skipped_tasks.add(due.id)
                    _switched_off(report, say, due.id, agent.id, str(exc))
                    continue
                if isinstance(exc, TreeUnavailable) or (
                    origin is not None
                    and isinstance(exc, AgentOverBudget)
                    and not isinstance(exc, SpecialistOverBudget)
                ):
                    # The cause is in the task's tree, not in its agent:
                    # this one task waits, and the agent's others are
                    # looked at next.
                    skipped_tasks.add(due.id)
                    if isinstance(exc, AgentOverBudget) and origin is not None:
                        no_room.setdefault(origin.payer_agent_id, str(exc))
                        report.over_budget.append(
                            {
                                "agent": origin.payer_agent_id,
                                "task": due.id,
                                "message": str(exc),
                            }
                        )
                    _held_back(report, due.id, agent.id, str(exc))
                    continue
                skipped.add(agent.id)
                if isinstance(exc, AgentOverBudget):
                    # Not a fault of the agent: a limit a person set, doing
                    # what it is for. Its tasks wait. Said all the same, and
                    # with exit 1: work that was due did not start.
                    _passed_over(report, agent.id, str(exc))
                else:
                    unopened.add(due.id)
                    report.problems.append(
                        f"task {due.id} of agent {agent.id} was not started and is still "
                        f"queued, and so are the agent's other tasks: {exc}"
                    )
                continue
            try:
                if interrupted():
                    # Ctrl-C while this look was preparing a run: nothing is
                    # claimed after a person asked the worker to stop.
                    report.interrupted = True
                    return
                claim = queue.claim(
                    scope,
                    due.id,
                    worker=report.worker,
                    agent_revision=agent.revision,
                    lease_seconds=args.lease_seconds,
                )
                if claim is not None:
                    say(
                        f"Claimed task {claim.task.id} for agent {agent.id} "
                        f"(attempt {claim.task.attempts} of {claim.task.max_attempts})"
                    )
                    _run_claim(
                        args,
                        settings,
                        scope,
                        queue,
                        claim,
                        parts,
                        report,
                        say,
                        err,
                        stop_reason,
                        interrupted,
                        delegations=delegations,
                    )
                    if report.tasks and report.tasks[-1].get("error_code") == AGENT_BUDGET_CODE:
                        # The look above saw room and the reservation, which
                        # decides, did not. The task was handed back. The
                        # agent's next task would be too, so it is passed
                        # over, and the other agents go on. Why is what the
                        # reservation said: this code does not guess.
                        why = report.last_error or (
                            "the reservation refused it for the agent's budget"
                        )
                        # Whose budget it was is what the reservation
                        # said (``AgentBudgetExceeded.agent_id``, carried by
                        # the outcome), not a second look at the ledger: by
                        # now another run may have settled and both may have
                        # room. A refusal that names nobody is taken to be
                        # the payer's.
                        if origin is None or report.last_refused == agent.id:
                            # The agent's own budget (for a delegated task:
                            # the one of the agent that runs it, which is
                            # counted too). None of its tasks would be
                            # admitted.
                            skipped.add(agent.id)
                            _passed_over(
                                report, agent.id, why, handed_back=str(report.tasks[-1]["task"])
                            )
                        else:
                            # The budget is the paying agent's. The other
                            # tasks it pays for wait, and this agent's own
                            # go on.
                            no_room.setdefault(origin.payer_agent_id, why)
                            _held_back(report, due.id, agent.id, why)
            finally:
                # Defensive cleanup. Workers never load plugins (ADR-0030).
                security.close_plugin_hosts()
        if claim is None:
            # Another worker took it, or its agent changed since it was
            # looked up: look again, but not forever.
            lost_claims += 1
            if lost_claims > most_lost_claims:
                report.problems.append("stopped: too many claims were lost to other workers")
                return


def _passed_over(report: _Report, agent_id: str, why: str, *, handed_back: str = "") -> None:
    """Record that an agent's tasks wait for its budget.

    Always in ``over_budget``. A problem (a line, and exit 1) only the first
    time this worker has this to say: a worker that loops meets the same
    agent at every look.
    """
    report.over_budget.append({"agent": agent_id, "message": why})
    problem = (
        f"agent {agent_id} was passed over and its tasks stay queued: {why}"
        if not handed_back
        else f"agent {agent_id} was passed over after task {handed_back} was handed back, "
        f"and its tasks stay queued: {why}"
    )
    if f"{agent_id}: {why}" not in report.said:
        report.said.add(f"{agent_id}: {why}")
        report.problems.append(problem)


def _switched_off(
    report: _Report, say: Callable[[str], None], task_id: str, agent_id: str, why: str
) -> None:
    """Record that one delegated task waits for a switch a person turned.
    In ``held``, with a line, the first time this worker has it to say. Not
    a problem: the start's exit code does not count it (ADR-0021, 15.5)."""
    if f"held {task_id}: {why}" not in report.said:
        report.said.add(f"held {task_id}: {why}")
        report.held.append({"task": task_id, "agent": agent_id, "message": why})
        say(f"Task {task_id} of agent {agent_id} waits and was not started: {why}")


def _orphan_text(reason: str) -> str:
    """Why a task was cancelled instead of queued again, for a line."""
    if reason == TREE_CANCELLED:
        return "its tree was cancelled while it was running"
    return "the task that delegated it completed without waiting for it any longer"


def _report_below(
    say: Callable[[str], None],
    entry: dict[str, object],
    task_id: str,
    abandoned: tuple[str, ...],
    left_running: tuple[str, ...],
) -> None:
    """Say what the end of ``task_id`` did to the tasks below it. The task
    stopped waiting for them, so nobody would read what they answer: the
    queued ones were cancelled in the same write, and the running ones,
    which can't be stopped from the store, will not be queued again."""
    if abandoned:
        entry["abandoned"] = list(abandoned)
        say(
            f"Task {task_id} ended while {len(abandoned)} task(s) below it were still "
            f"queued and nobody waits for them: cancelled with it ({', '.join(abandoned)})"
        )
    if left_running:
        entry["left_running"] = list(left_running)
        say(
            f"Task {task_id} ended while {len(left_running)} task(s) below it were running "
            f"({', '.join(left_running)}): a running task can't be stopped, so each ends "
            "its run, and is cancelled instead of queued again if that run does not finish it"
        )


def _held_back(report: _Report, task_id: str, agent_id: str, why: str) -> None:
    """Record that one delegated task waits for something in its tree. A
    problem (a line, and exit 1) the first time this worker has it to say
    about this task: a worker that loops meets it at every look."""
    if f"task {task_id}: {why}" not in report.said:
        report.said.add(f"task {task_id}: {why}")
        report.problems.append(
            f"task {task_id} of agent {agent_id} was not started and is still queued, and "
            f"the agent's other tasks go on: {why}"
        )


def _lineage(
    agents: SQLiteAgentStore,
    delegations: SQLiteDelegationStore,
    scope: Scope,
    task_id: str,
    *,
    waiting: bool = True,
) -> tuple[DelegationRecord | None, tuple[AgentConfig, ...]]:
    """Where a task hangs in its delegation tree: its own delegation (None
    for a task nobody delegated) and the configuration, *as stored now*, of
    every agent above it, nearest first.

    The ceiling stored with a delegation is what the asking run could do
    then. This is what the agents above may do today, and a run is narrowed
    by both (ADR-0021, section 14): a tool, an approval or a limit taken
    away since is taken away from work that is still queued.

    Raises:

    * :class:`_Revoked`: an agent above no longer lists the agent below it,
      or no longer has the ``delegate`` tool. The task is to be failed.
    * :class:`TreeUnavailable`: an agent above is gone. The task waits, and
      that is a problem a person has to see.
    * :class:`TreeSwitchedOff`: an agent above is switched off (only with
      ``waiting``). The task waits, like one whose payer is off: a switch
      is expected to be turned on again.
    * :class:`StorageError`: a row can't be read.
    """
    rows = delegations.lineage(scope, task_id)
    if not rows:
        return None, ()
    revoked = unavailable = switched_off = ""
    above: list[AgentConfig] = []
    for row in rows:
        upper = agents.get_agent(scope, row.parent_agent_id)
        if upper is None:
            unavailable = unavailable or (
                f"its work was delegated on behalf of agent {row.parent_agent_id}, which is "
                "gone: delegated work does not run without every agent it was delegated for"
            )
            continue
        if row is rows[0] and row.verifies:
            # A task that checks an answer (ADR-0021, section 17). The right
            # it runs on is not a place in a list: it is that the agent the
            # work was done for still names this agent as its verifier.
            if upper.config.verify_with != row.agent_id:
                revoked = revoked or (
                    f"agent {upper.id} no longer has agent {row.agent_id} check what it "
                    "delegates: the check was withdrawn after this task was queued"
                )
        elif row.agent_id not in upper.config.delegates or DELEGATE_TOOL not in upper.config.tools:
            revoked = revoked or (
                f"agent {upper.id} may no longer delegate to agent {row.agent_id}: the "
                "delegation was withdrawn after this task was queued"
            )
        if waiting and upper.status != "enabled":
            switched_off = switched_off or (
                f"its work was delegated on behalf of agent {upper.id}, which is switched "
                "off: delegated work does not run while an agent it was delegated for is off"
            )
        above.append(upper.config)
    if revoked:
        raise _Revoked(revoked)
    if unavailable:
        raise TreeUnavailable(unavailable)
    if switched_off:
        raise TreeSwitchedOff(switched_off)
    return rows[0], tuple(above)


def _allowance(agent: AgentRecord) -> AgentAllowance:
    """Whose runs these are and what the agent may spend, for the ledger."""
    return AgentAllowance(
        agent_id=agent.id, day=agent.config.budget_day, month=agent.config.budget_month
    )


def _why_over_budget(
    agent: AgentRecord, periods: tuple[PeriodStatus, ...], free: bool | None
) -> str | None:
    """Why no run of ``agent`` would be admitted now, or None.

    The rule of the reservation (``sqlite_usage._admit_agent``), read
    without the lock: this is what makes an agent *wait*, and the two must
    agree, or a task is claimed, refused and handed back until it fails.

    ``free``: whether every model that may answer is priced at 0. None: not
    known here, and then the rule about a remainder of 0 is left to whoever
    knows.
    """
    nothing_allowed = ""
    for period in periods:
        if period.other_currencies:
            return (
                f"its {period.period} budget is counted in {period.currency}, and its runs "
                f"of {period.key} (UTC) were counted in "
                f"{', '.join(period.other_currencies)}: two currencies can't be added"
            )
        if period.available < 0 or (period.available == 0 and period.amount > 0):
            held = (
                f", {format_money(period.reserved)} reserved by runs that have not finished"
                if period.reserved
                else ""
            )
            return (
                f"its {period.period} budget of {format_money(period.amount)} "
                f"{period.currency} has nothing left for {period.key} (UTC): "
                f"{format_money(period.spent)} spent{held}"
            )
        if period.available == 0 and not nothing_allowed:
            nothing_allowed = f"its {period.period} budget is 0 {period.currency}"
    if not nothing_allowed and agent.config.max_cost == 0:
        nothing_allowed = "its cost limit per run (--max-cost) is 0"
    if nothing_allowed and free is False:
        # A budget of 0 is not "used up": it admits a run that can spend
        # nothing, and no other.
        return (
            f"{nothing_allowed}, which admits only a run whose every model is priced at 0, "
            "and a model that may answer its runs has a price above 0. Its tasks wait until "
            "that is changed (`vanthor agents update`)"
        )
    return None


def _look_at_budget(settings: Settings, scope: Scope, agent: AgentRecord) -> None:
    """The agent's budget, looked at before anything is built for its run.

    Raises :class:`AgentOverBudget` when it has no room. It reads the
    ledger with a connection that can't write, and builds no provider and
    loads no plugin, so an agent that waits for its budget costs a worker
    that polls one read per look.

    Whatever can't be said from here is not decided here: a price table
    that does not load, a model without a price, a ledger that can't be
    read. :func:`_for_agent` looks again with the run's own provider, and
    the reservation decides.
    """
    allowance = _allowance(agent)
    if not allowance.limited:
        return
    try:
        of_agent = _agent_settings(settings, agent)
        prices = of_agent.prices()
        models = budget_cli.priced_models(
            of_agent,
            scenario=False,
            provider_name=of_agent.provider,
            model=of_agent.provider_config().resolved_model(),
        )
        periods = read_agent_periods(
            settings.database_path(),
            scope,
            allowance,
            currency=prices.currency,
            now=budget_cli.now(),
        )
    except (RunUnavailable, ConfigurationError, StorageError, ValueError):
        return
    found = [prices.price_for(provider, model) for provider, model in models]
    free = (
        None
        if not found or any(price is None for price in found)
        else all(price is not None and price.is_free for price in found)
    )
    problem = _why_over_budget(agent, periods, free)
    if problem is not None:
        raise AgentOverBudget(problem)


def _billed(
    queue: SQLiteAgentStore, scope: Scope, agent: AgentRecord, origin: DelegationRecord | None
) -> AgentRecord:
    """The agent a task's run is counted against, as the budget code wants
    it: ``agent`` itself for a task nobody delegated.

    For a delegated task (ADR-0021) it is the agent the tree began with: a
    record with **that agent's name and budget** and this agent's provider,
    model and cost limit. So a delegating agent's budget holds everything done
    on its behalf, and an agent with nothing left can't go on spending
    through a specialist.

    Fails closed, as :class:`TreeUnavailable` (nothing is claimed, the task
    stays queued, and its agent's other tasks go on): the payer is gone or
    switched off.

    An agent with a budget of its own was not run here in slice 1. Since
    slice 2 its run is counted against **both** budgets: the caller binds
    the ledger to the payer and, as the second agent, to this one
    (:func:`_for_agent`, ADR-0021, section 15.4).
    """
    if origin is None:
        return agent
    payer = queue.get_agent(scope, origin.payer_agent_id)
    if payer is None:
        raise TreeUnavailable(
            f"its work was delegated on behalf of agent {origin.payer_agent_id}, which is "
            "gone: delegated work does not run without the agent that pays for it"
        )
    if payer.status != "enabled":
        raise TreeSwitchedOff(
            f"its work was delegated on behalf of agent {origin.payer_agent_id}, which is "
            "switched off: delegated work does not run without the agent that pays for it"
        )
    # The payer's configuration (its name and its budget), answered by this
    # agent's provider and model and bounded by this agent's cost per run.
    return payer.model_copy(
        update={
            "config": payer.config.model_copy(
                update={
                    "provider": agent.config.provider,
                    "model": agent.config.model,
                    "max_cost": agent.config.max_cost,
                }
            )
        }
    )


def _for_agent(
    parts: RunParts, scope: Scope, agent: AgentRecord, *, also: AgentRecord | None = None
) -> RunParts:
    """``parts`` with a ledger that records the run under the agent's name
    and holds it to the agent's own budget (ADR-0020, slice 4).

    Before anything is claimed, the agent's budget is looked at once more,
    now with the ledger and the provider the run will use. With no room,
    :class:`AgentOverBudget`: the agent is passed over and its tasks wait,
    instead of each being claimed, refused by the reservation and handed
    back until it fails. The look decides nothing else. A run that is
    claimed still reserves under the write lock, and that is what holds two
    workers that looked at the same moment.

    ``also`` is the agent that runs a delegated task, when ``agent`` is the
    one that pays for it: the run is counted against both, and is admitted
    only if both have room (ADR-0021, section 15.4). Its own budget with no
    room is :class:`SpecialistOverBudget`.

    Fails closed: an agent with a budget and no ledger that can enforce it
    is not run.
    """
    allowance, ledger = _allowance(agent), parts.spending
    second = None if also is None else _allowance(also)
    if not isinstance(ledger, AgentSpending):
        for record, limits in ((agent, allowance), (also, second)):
            if record is not None and limits is not None and limits.limited:
                raise RunUnavailable(
                    f"agent {record.id} has a spending budget, and the usage ledger that "
                    "would enforce it is not available"
                )
        return parts
    for record, limits, over in (
        (agent, allowance, AgentOverBudget),
        (also, second, SpecialistOverBudget),
    ):
        if record is None or limits is None or not limits.limited:
            continue
        try:
            periods = ledger.agent_periods(scope, limits, currency=parts.prices.currency)
        except StorageError as exc:
            raise RunUnavailable(
                f"the budget of agent {record.id} can't be read: {exc.message}"
            ) from exc
        problem = _why_over_budget(record, periods, _spends_nothing(parts))
        if problem is not None:
            raise over(problem)
    return replace(parts, spending=ledger.for_agent(allowance, also=second))


def _unpriced(parts: RunParts) -> tuple[str, ...]:
    """Which models that may answer this run have no price: a run that is
    held to a limit of money and can't say what it cost is not started."""
    try:
        return tuple(
            f"{provider}/{model}"
            for provider, model in candidate_models(parts.provider, parts.model)
            if parts.prices.price_for(provider, model) is None
        )
    except Exception:
        return ("(the models of this run can't be listed)",)


def _spends_nothing(parts: RunParts) -> bool:
    """Whether every model that may answer this run is priced at 0: the
    question the runtime asks before it reserves, asked the same way. A
    model with no price is not free."""
    try:
        found = [
            parts.prices.price_for(provider, model)
            for provider, model in candidate_models(parts.provider, parts.model)
        ]
    except Exception:
        return False
    return bool(found) and all(price is not None and price.is_free for price in found)


def _agent_settings(settings: Settings, agent: AgentRecord) -> Settings:
    """The worker's settings, with the agent's provider and model if it names any."""
    overrides: dict[str, object] = {}
    if agent.config.provider is not None:
        overrides["provider"] = agent.config.provider
    if agent.config.model is not None:
        overrides["model"] = agent.config.model
    if not overrides:
        return settings
    try:
        return Settings.model_validate({**settings.model_dump(), **overrides})
    except ValidationError as exc:
        problems = "; ".join(error["msg"] for error in exc.errors())
        raise RunUnavailable(
            f"agent {agent.id}'s provider or model can't be used: {problems}"
        ) from exc


def limits_of(config: AgentConfig) -> ExecutionLimits:
    """The run limits an agent's configuration stores."""
    return ExecutionLimits(
        max_iterations=config.max_iterations,
        max_tool_calls=config.max_tool_calls,
        timeout_seconds=config.timeout_seconds,
        max_total_tokens=config.max_total_tokens,
        max_cost=config.max_cost,
    )


def _run_claim(
    args: argparse.Namespace,
    settings: Settings,
    scope: Scope,
    queue: TaskQueue,
    claim: Claim,
    parts: RunParts,
    report: _Report,
    say: Callable[[str], None],
    err: TextIO,
    stop_reason: Callable[[], str | None],
    interrupted: Callable[[], bool] = lambda: False,
    *,
    delegations: SQLiteDelegationStore | None = None,
) -> None:
    verbose = not args.quiet and not args.json
    task, config = claim.task, claim.agent.config
    # Delegation (ADR-0021). A task another task delegated runs under a
    # ceiling: its agent's configuration, narrowed to what the delegating
    # run could do. A ceiling that can't be read fails the task: it is
    # never run without one. And what this task's own children answered is
    # made ready for the model: cleaned of secrets, then cut.
    unrunnable = unrunnable_code = ""
    shown: tuple[DelegatedResult, ...] = ()
    if delegations is not None:
        try:
            config, shown = _delegation_setup(settings, scope, claim, parts, delegations, say)
        except _Revoked as exc:
            unrunnable, unrunnable_code = str(exc), DELEGATION_REVOKED
        except _NothingToCheck as exc:
            unrunnable, unrunnable_code = str(exc), NOTHING_TO_CHECK
        except (StorageError, TreeUnavailable) as exc:
            # A row that can't be read, or an agent above that is gone.
            unrunnable = str(getattr(exc, "message", exc))
            unrunnable_code = INVALID_DELEGATION
        except ValueError as exc:
            unrunnable, unrunnable_code = str(exc), INVALID_AUTHORITY
    # An engineering assignment (ADR-0022, slice 3). A task one of its
    # stages was queued for is run as that stage or not at all: with the
    # file tools of that one assignment in this run's registry, and no
    # other tool. For every other task this is None and changes nothing.
    stage: forge_run.StageRun | None = None
    # A stage's task that was refused is not tried again, whatever
    # attempts it has: its assignment failed with the refusal.
    stage_refused = False
    # And one that was not run for a cause that passes by itself goes back
    # to the queue, uncounted (ADR-0022, section 18.12).
    handed_back = False
    # A run that is a check of another kind than a delegated answer's (the
    # review of an assignment's change set): it sets off no trigger of its
    # agent, also when it was refused before it started.
    checking = False
    if not unrunnable:
        try:
            stage = forge_run.prepare(
                settings,
                scope,
                claim,
                parts.registry,
                spending=parts.spending,
                unpriced=lambda: _unpriced(parts),
                clean=redactor(parts.stored_text_secrets()),
            )
        except forge_run.NotRun as exc:
            unrunnable, unrunnable_code = str(exc), exc.code
            stage_refused, checking = not exc.hand_back, exc.checking
            handed_back = exc.hand_back
    if not unrunnable and forge_run.runs_coder_process(claim.agent):
        # An agent that names the Claude Code CLI has no model, and nothing
        # starts that CLI (ADR-0030). A stage's task of such an agent was
        # refused by ``forge_run.prepare`` above. This is every other task
        # of it: refused here, for good, before anything is called.
        unrunnable = (
            f"agent {claim.agent.id} names the Claude Code CLI instead of a model, which "
            "this build of VANTHOR never starts (ADR-0030): this task was not run"
        )
        unrunnable_code, stage_refused = forge_run.CODER_ONLY_CODE, True
    # Credentials may have been configured after the task was queued.
    clean_context = redactor(parts.stored_text_secrets())
    if not unrunnable and clean_context(task.objective) != task.objective:
        unrunnable = "the queued objective contains a known credential"
        unrunnable_code = "credential_in_prompt"
    if stage is not None and stage.checking:
        # A check (ADR-0021, section 17, and ADR-0022, section 18): no
        # tool, no approval and nobody to delegate to, whatever the agent
        # has, and shown the work it is to check and nothing else.
        checking = True
        config, shown = for_checking(config), stage.shown
    known = set(parts.registry.names())
    # The delegate tool is built per run, and only for an agent that has
    # someone to delegate to: its absence is not a tool that went missing.
    # Nor is a file tool's, in a run that is no stage of an assignment.
    missing = sorted(set(config.tools) - known - {DELEGATE_TOOL} - forge_run.TOOL_NAMES)
    withheld = sorted(set(missing) & parts.withheld_tools)
    if withheld and not unrunnable:
        unrunnable = (
            f"agent {claim.agent.id} names {', '.join(withheld)}, which an enabled plugin "
            "provides: a worker loads no plugin (ADR-0030), and the task is not run "
            "without a tool its agent was given. Run the work in the foreground with "
            "`vanthor run`, or take the tool from the agent, and retry the task"
        )
        unrunnable_code = TOOL_UNAVAILABLE
    missing = sorted(set(missing) - set(withheld))
    if missing and not unrunnable:
        # The same rule for a tool that is missing for any other reason
        # (review of Phase 1, 2026-12-21). Until then the run went on
        # without it, with one line on the error stream.
        unrunnable = (
            f"agent {claim.agent.id} names {', '.join(missing)}, which is not a tool of {scope} "
            "any more (its plugin was disabled or removed, or this version has no such tool): "
            "the task is not run without a tool its agent was given. Make the tool "
            "available again, or take it from the agent with `vanthor agents update`, and "
            "then `vanthor agents retry` the task"
        )
        unrunnable_code = TOOL_UNAVAILABLE
    events = EventBus()
    # Nobody is watching this run, so what it writes about itself outside
    # the database is cleaned like what it stores in it: the console lines
    # (cron mails them, a service manager keeps them) and the events file.
    # A file next to the database that held the same events raw would make
    # the stored log's cleaning pointless.
    if verbose:
        events.add(
            runlog.CleanedSink(ConsoleSink(err), parts.stored_text_secrets), name=runlog.CONSOLE
        )
    if args.events_file:
        events.add(
            runlog.CleanedSink(JsonlSink(args.events_file), parts.stored_text_secrets),
            name=runlog.EVENTS_FILE,
        )
    # What the run publishes is also stored, cleaned of secrets, for
    # `vanthor agents log`. Always: nobody is watching this run.
    stored: runlog.RunLogSink | None = None
    log_problem: str | None = None
    try:
        stored = runlog.RunLogSink(
            runlog.open_log(settings.database_path()), scope, claim, parts.stored_text_secrets
        )
        events.add(stored)
    except StorageError as exc:
        # The task is claimed, and a log is not worth a task: it runs, and
        # the start says that this run left no log.
        log_problem = f"no events of task {task.id} are stored: {exc.message}"
    token = CancellationToken()
    keeper = LeaseKeeper(queue, scope, claim, token, lease_seconds=args.lease_seconds)
    handler = InterruptHandler(token, err, announce=verbose)
    # One block from before the run to after the write that records it. The
    # keeper extends the claim for all of it, and a Ctrl-C in any part of it
    # goes to the handler: during the run it ends the run, after the run it
    # only marks the token, and the worker stops once the outcome is stored.
    # (The second Ctrl-C still ends the process at once: see cli/interrupt.)
    with keeper, handling_interrupts(handler):
        if interrupted():
            # A Ctrl-C that arrived after the last check and before this
            # handler was in place went to the loop's own handler, which
            # only remembers it. Nothing would cancel this run, and the
            # worker would go on for a whole task after being told to stop.
            # So the question is asked once more, now that every later
            # signal reaches the run: the token is interrupted, the run
            # ends before its first model call, and the task is handed back.
            token.interrupt("interrupted by the user (Ctrl-C)", source=INTERRUPT_SOURCE)
        try:
            if unrunnable:
                raise _Unrunnable(unrunnable)
            # The tool calls of this task that may change something are
            # written down under this claim before they start (ADR-0031).
            # And what earlier runs of the task left without an answer is
            # read now: this run is told, and is refused the tools no
            # person has looked at. If that can't be read, the run does not
            # start (the error below): it must not go on as if there were
            # nothing to know.
            effects = effects_cli.open_effects(settings.database_path())
            earlier = effects.list_effects(scope, task.id)
            # ``config`` is already under the ceiling of whoever delegated
            # the task (ADR-0033), and a stage has its own tools only.
            agent_tools = frozenset(config.tools)
            if stage is not None:
                agent_tools &= stage.tools
            # A stage's run of an assignment with a cost limit of its own
            # reserves with the same ledger, bound to that limit too: it can
            # only narrow.
            spending = parts.spending if stage is None or stage.spending is None else stage.spending
            objective = task.objective + effects_cli.note(earlier)
            approver = BackgroundApprover(config.preapproved, config.preapproved_from)
            recorded = effects_cli.claimed(effects, scope, claim)
            if turns.TURN_SERVICE:
                execution = run_turn_sync(
                    Turn(
                        scope=scope,
                        text=objective,
                        agent_id=claim.agent.id,
                        # A task continues no conversation and leaves none.
                        session_id=None,
                        session_revision=None,
                        keep=Keep.NOTHING,
                        tools=True,
                        denied_tools=frozenset(),
                        agent_tools=agent_tools,
                        unknown_outcomes=effects_cli.told(earlier),
                        memory=parts.knowledge is not None,
                        stream=False,
                        limits=limits_of(config),
                        context=TaskContext(
                            budget=settings.context_budget(),
                            max_output_tokens=settings.max_output_tokens,
                            instructions=config.instructions,
                            delegated=shown,
                        ),
                        cancel=token,
                    ),
                    TurnParts(
                        provider=parts.provider,
                        model=parts.model,
                        prices=parts.prices,
                        registry=parts.registry,
                        own_tools=(),
                        policy=parts.policy,
                        # Nobody is here to be asked, also in a worker that a
                        # person started at a terminal.
                        person=False,
                        approver=approver,
                        audit=parts.audit,
                        audit_key=parts.audit_key,
                        sessions=None,
                        in_memory_sessions=None,
                        knowledge=parts.knowledge,
                        spending=spending,
                        stop_check=stop_reason,
                        secrets=parts.broker,
                        clean=clean_context,
                        effects=recorded,
                        events=events,
                    ),
                ).execution
            else:
                policy = ExecutionPolicy(
                    workspace=parts.policy,
                    user_id=scope.user_id,
                    workspace_id=scope.workspace_id,
                    agent_tools=agent_tools,
                    tools=True,
                    denied_tools=frozenset(),
                    own_tools=frozenset(),
                    person=False,
                )
                runtime = AgentRuntime(
                    provider=parts.provider,
                    registry=policy.offered(parts.registry),
                    policy=policy,
                    approver=policy.approver(approver),
                    audit=parts.audit,
                    audit_key=parts.audit_key,
                    model=parts.model,
                    limits=limits_of(config),
                    events=events,
                    prices=parts.prices,
                    context=ContextBuilder(
                        system_prompt=agent_system_prompt(config.instructions),
                        budget=settings.context_budget(),
                        max_output_tokens=settings.max_output_tokens,
                    ),
                    knowledge=parts.knowledge,
                    spending=spending,
                    stop_check=stop_reason,
                    secrets=parts.broker,
                    clean_context=clean_context,
                    effects=recorded,
                )
                execution = runtime.run_sync(
                    objective,
                    agent_id=claim.agent.id,
                    user_id=scope.user_id,
                    workspace_id=scope.workspace_id,
                    cancel=token,
                    delegated=shown,
                    unknown_outcomes=effects_cli.told(earlier),
                )
            # The answer and the error message are stored with the task, so
            # they are cleaned like the log is, and before they are cut.
            outcome = _cleaned(
                _outcome(execution), execution, redactor(parts.stored_text_secrets())
            )
            if outcome.result is not None:
                outcome = _with_proposable(
                    outcome, tuple(parts.stored_text_secrets()), parts.audit_key
                )
        except _Unrunnable as exc:
            # Nothing ran. A counted attempt: it would end the same way
            # next time, and a person has to look.
            outcome = TaskOutcome(
                state="failed",
                error_code=unrunnable_code,
                error_message=str(exc)[:MAX_ERROR_CHARS],
                final=stage_refused
                or unrunnable_code in {"credential_in_prompt", TOOL_UNAVAILABLE},
                # Nothing ran. Whether that hands the task back is the
                # queue's decision, by the code (HAND_BACK_CODES).
                attempted=not handed_back,
            )
        except Exception as exc:
            # The runtime does not raise for a run that failed. Whatever this
            # is, the task must not be left to wait for its lease: it is
            # reported as a failed attempt, in the harness's words only.
            outcome = TaskOutcome(
                state="failed",
                error_code="worker_error",
                error_message=f"the worker failed while running the task ({type(exc).__name__})",
            )
        if checking or (stage is not None and outcome.error_code in stage.final_codes):
            # A check fires no trigger. And a stage's run that ended for a
            # reason no later attempt changes is not tried again.
            outcome = outcome.model_copy(
                update={
                    "checking": checking,
                    "final": outcome.final
                    or (stage is not None and outcome.error_code in stage.final_codes),
                }
            )
        # While the claim is still this worker's: the log's writes name it.
        if stored is not None:
            log_problem = stored.close()
        finished, problem, late_interrupt = _record_outcome(
            queue, scope, claim, outcome, keeper, args.retry_delay, say
        )
        keeper.stop()
    report.interrupted = token.source == "interrupt" or handler.count > 0 or late_interrupt
    report.last_error = outcome.error_message or ""
    report.last_refused = outcome.refused_agent
    entry: dict[str, object] = {
        "task": task.id,
        "agent": claim.agent.id,
        "run": claim.run,
        "execution_id": outcome.execution_id or None,
        "state": outcome.state,
        "error_code": outcome.error_code or None,
        "recorded": finished is not None and finished.accepted,
        # Also false for a claim that was lost while the run went on: the
        # store refused its events from then on, so its log is not whole.
        "events_stored": log_problem is None and not (stored is not None and stored.refused),
        # How many events the console or --events-file did not get (B08).
        "events_undelivered": sum(entry.events for entry in events.undelivered()),
    }
    # Said as a problem, like a stored log that could not be written: the
    # worker did not do all it was asked to, so its exit code says so. The
    # task is not touched by it. Its outcome is recorded as the run ended,
    # and a recorded task is not due again, so nothing is run twice. (Where
    # the outcome itself could not be recorded, the problem below says what
    # becomes of the task.)
    kept = (
        ". The task's outcome is recorded as it ended, and it is not run again"
        if finished is not None and finished.accepted
        else ""
    )
    for line in runlog.loss_lines(events.undelivered(), f"task {task.id}", args.events_file):
        report.problems.append(line + kept)
    if stored is not None and stored.left_out:
        say(
            f"The stored event log of task {task.id} is cut: {stored.left_out} event(s) past "
            "the bound of one run's log were not stored"
        )
    if log_problem is not None and (finished is None or finished.accepted):
        # Not for a claim that was lost: its log was refused with it.
        report.problems.append(log_problem)
    if finished is None:
        # The run ended and nothing could be written about it. The task is
        # still claimed. Nothing else is started: the database that refused
        # this write would refuse the next one.
        entry["status"] = UNREPORTED
        report.tasks.append(entry)
        report.halted = True
        report.problems.append(
            f"task {task.id} ended ({outcome.state}) and its outcome could not be recorded: "
            f"{problem}. It is still claimed. When its lease runs out it is taken back as "
            "lease_expired, and is run again only if it has attempts left"
        )
        return
    if not finished.accepted or finished.task is None:
        # The lease ran out and the task was taken back, or the keeper saw
        # that it was. The run's result is not the task's result.
        entry["status"] = "lease_lost"
        report.tasks.append(entry)
        say(
            f"Task {task.id} was no longer this worker's when its run ended "
            f"({outcome.state}): nothing was recorded for it"
        )
        return
    entry["status"] = (
        DELEGATED if finished.delegated and not finished.orphaned else finished.task.status
    )
    report.tasks.append(entry)
    if stage is not None:
        entry["assignment"], entry["stage"] = stage.assignment, stage.stage
    if stage is not None or stage_refused:
        # In the same start, so that the summary of this start is true of
        # the assignment too. The store decides, from the stored rows.
        forge_run.settle_stages(settings, scope, say)
    if finished.orphaned:
        # It would have gone back to the queue, and nobody waits for it.
        entry["cancelled_because"] = finished.orphaned
        say(
            f"Task {task.id} was cancelled instead of queued again "
            f"({outcome.state}): {_orphan_text(finished.orphaned)}"
        )
    elif finished.delegated:
        say(
            f"Task {task.id} delegated {finished.delegated} task(s) and is back in the queue: "
            "it is run again when they are over, and is shown what they answered "
            f"(`vanthor agents tree {task.id}`)"
        )
    else:
        say(_ending(finished.task, outcome, handed_back=finished.handed_back))
    _report_verification(report, say, entry, task.id, finished)
    _report_proposal(report, say, entry, task.id, finished)
    _report_below(say, entry, task.id, finished.abandoned, finished.left_running)
    _report_triggers(report, say, finished.fired, finished.trigger_notices)
    if finished.handed_back and outcome.error_code in _HALTING_CODES:
        # The budget has no room, or the stop file is there. The next task
        # would be claimed only to be handed back as well.
        report.halted = True
        report.problems.append(
            f"stopped after task {task.id} was handed back ({outcome.error_code}): "
            "nothing else was claimed"
        )


def _report_verification(
    report: _Report,
    say: Callable[[str], None],
    entry: dict[str, object],
    task_id: str,
    finished: Finished,
) -> None:
    """What the end of a task did about verification (ADR-0021, section
    17): the check the harness queued for its answer, the check that was due
    and was not queued, or, for a task that was itself a check, the verdict
    the harness read. Words and IDs only: never the checker's reason."""
    if finished.verification_task:
        entry["verification"] = {
            "task": finished.verification_task,
            "agent": finished.verification_agent,
        }
        say(
            f"The answer of task {task_id} is checked by agent {finished.verification_agent} "
            f"(task {finished.verification_task}): the task that waits for it is run again "
            "when the check is over too"
        )
    elif finished.verification_skipped:
        entry["verification_skipped"] = finished.verification_skipped
        text = finished.verification_note or f"the answer of task {task_id} is not checked"
        if finished.verification_skipped in {"failed", "invalid"}:
            # Something is wrong with what is stored. The other reasons are
            # rules doing what they are for, and are said without exit 1.
            report.problems.append(text)
        else:
            say(text[:1].upper() + text[1:] + f" ({finished.verification_skipped})")
    if finished.verdict:
        entry["verdict"] = finished.verdict
        entry["verdict_parsed"] = finished.verdict_parsed
        say(
            f"Task {task_id} checked another task's answer: {finished.verdict}"
            + (
                ""
                if finished.verdict_parsed
                else " (its answer ended in no verdict that could be read)"
            )
            + ". A verdict changes nothing by itself: it is shown beside the answer"
        )


def _with_proposable(
    outcome: TaskOutcome, secret_values: Iterable[str], audit_key: bytes | None
) -> TaskOutcome:
    """``outcome`` with the text that may be proposed as knowledge
    (ADR-0021, section 18), and with what the audit log may hold of it.

    **Cleaned after it is put in a document's form, not only before.** The
    stored answer was cleaned as the model wrote it. A document's form
    folds fullwidth letters and removes zero-width characters and soft
    hyphens, so a secret that was spelled with one of those passed that
    cleaning and would be spelled plainly here. So the form is made first
    and cleaned again, and the store changes no character afterwards
    (section 18.10, H1). The digest is of this same text. A secret that is
    not itself in that form is looked for in both spellings.

    Prepared here because the secrets and the audit key are here, for every
    answer: whether one is proposed is the store's decision."""
    values = [value for value in secret_values if value]
    clean = redactor([*values, *(proposal_text(value) for value in values)])
    text = clean(proposal_text(outcome.result)).strip()
    changes: dict[str, object] = {"proposable": text}
    if audit_key:
        changes["answer_digest"] = proposal_digest(audit_key, text)
    return outcome.model_copy(update=changes)


def proposal_digest(key: bytes, text: str) -> str:
    """What an audit record holds of a text that is, or may be, proposed
    as knowledge: an HMAC under the audit key of the text exactly as a
    proposal stores it (no character is changed here: see
    ``_with_proposable``). The same function for the record of the proposal
    and for the record of a person's decision, so that the two can be
    compared while the key is the same."""
    return arguments_digest(key, {"proposed_knowledge": text})


def _report_proposal(
    report: _Report,
    say: Callable[[str], None],
    entry: dict[str, object],
    task_id: str,
    finished: Finished,
) -> None:
    """What the end of a task did about proposing its answer as project
    knowledge (ADR-0021, section 18): the proposal that now waits for a
    person, or the one that was due and was not stored. IDs and reasons
    only: never the text."""
    if finished.proposal:
        entry["proposal"] = finished.proposal
        say(
            f"The answer of task {task_id} is proposed as project knowledge "
            f"({finished.proposal}). It is not knowledge, and no run is shown it, unless a "
            f"person accepts it: `vanthor knowledge proposals show {finished.proposal}`"
        )
    elif finished.proposal_skipped:
        entry["proposal_skipped"] = finished.proposal_skipped
        text = (
            finished.proposal_note or f"the answer of task {task_id} is not proposed as knowledge"
        )
        if finished.proposal_skipped in {"failed", "invalid"}:
            # Something is wrong with what is stored. The other reasons are
            # rules doing what they are for, and are said without exit 1.
            report.problems.append(text)
        else:
            say(text[:1].upper() + text[1:] + f" ({finished.proposal_skipped})")


class _Unrunnable(Exception):
    """A claimed task that must not be run as it is stored."""


def _delegation_setup(
    settings: Settings,
    scope: Scope,
    claim: Claim,
    parts: RunParts,
    delegations: SQLiteDelegationStore,
    say: Callable[[str], None],
) -> tuple[AgentConfig, tuple[DelegatedResult, ...]]:
    """What delegation changes about one claimed task's run (ADR-0021):
    the configuration it runs under, and what it is shown.

    Also puts the ``delegate`` tool into this run's registry, built for
    this claim, when the agent may delegate at all: it has someone in its
    stored list, the tool among its tools, and is not already as deep as a
    delegation may go. Whether a call is *allowed* is still the workspace
    policy's decision, and whether it queues anything is the store's.
    """
    task = claim.task
    agents = read_store(settings.database_path())
    # Read again, now that the task is claimed. An agent above that was
    # switched off in the moment since the look is not a reason to fail a
    # claimed task: its stored configuration narrows the run all the same.
    origin, above = _lineage(agents, delegations, scope, task.id, waiting=False)
    config = narrowed_by_tree(
        claim.agent.config, None if origin is None else origin.ceiling(), above
    )
    if origin is not None and origin.verifies:
        # A check (ADR-0021, section 17): the verifier's configuration under
        # the ceiling of the work it checks and under every agent above,
        # and then with no tool, no approval and nobody to delegate to,
        # whatever the stored rows say. It is shown the work it checks, as
        # delimited data, and none of its own task's children (it has none).
        work = delegations.subject_of(scope, task.id)
        if work is None or work.status != "completed" or work.result is None:
            raise _NothingToCheck(
                f"task {origin.verifies}, whose answer this task was to check, has no answer "
                "to show any more"
            )
        return for_checking(config), prepared((work,), redactor(parts.stored_text_secrets()))
    depth = 0 if origin is None else origin.depth
    if config.delegates and DELEGATE_TOOL in config.tools and depth < MAX_DELEGATION_DEPTH:
        roles = {
            name: found.config.description
            for name in config.delegates
            if (found := agents.get_agent(scope, name)) is not None and found.status == "enabled"
        }
        clean = redactor(parts.stored_text_secrets())
        key = parts.audit_key or b""
        try:
            parts.registry.register(
                delegate_tool(
                    delegations,
                    scope,
                    task_id=task.id,
                    lease_token=claim.lease_token,
                    delegates=roles,
                    clean=clean,
                    # Under the audit key, like a call's arguments: a plain
                    # hash of a short sentence can be confirmed by guessing.
                    digest=lambda text: (
                        arguments_digest(key, {"delegated_objective": text}) if key else ""
                    ),
                )
            )
        except ToolRegistrationError:
            # A plugin of this workspace brings a tool of that name. It is
            # the plugin's tool then, and this run can't delegate.
            say(
                f"Agent {claim.agent.id} may delegate, but a plugin's tool is named "
                f"{DELEGATE_TOOL} in {scope}: this run can't delegate"
            )
    shown = prepared(delegations.results_for(scope, task.id), redactor(parts.stored_text_secrets()))
    return config, shown


def _report_triggers(
    report: _Report,
    say: Callable[[str], None],
    fired: Iterable[Fired],
    notices: Iterable[TriggerNotice],
) -> None:
    """Say what a task's ending set off. A follow-up that was queued is run
    by this same start if it has room (``--max-tasks``). A trigger that was
    due and queued nothing is a problem, so that the start exits with 1,
    unless a person's own switch is why: a disabled agent is not news."""
    for follow_up in fired:
        say(
            f"Trigger {follow_up.trigger_id} queued task {follow_up.task_id} for agent "
            f"{follow_up.agent_id}, after task {follow_up.source_task_id} (follow-up "
            f"{follow_up.depth} in its chain)"
        )
        report.triggered.append(
            {
                "trigger": follow_up.trigger_id,
                "task": follow_up.task_id,
                "agent": follow_up.agent_id,
                "after": follow_up.source_task_id,
                "depth": follow_up.depth,
            }
        )
    for notice in notices:
        report.trigger_notices.append(
            {
                "trigger": notice.trigger_id,
                "after": notice.source_task_id,
                "kind": notice.kind,
                "message": notice.message,
            }
        )
        if notice.kind == "target_unavailable":
            say(notice.message)
        else:
            report.problems.append(notice.message)


def _record_outcome(
    queue: TaskQueue,
    scope: Scope,
    claim: Claim,
    outcome: TaskOutcome,
    keeper: LeaseKeeper,
    retry_delay: float,
    say: Callable[[str], None],
) -> tuple[Finished | None, str, bool]:
    """Write how a claimed task's run ended, and do not give up early.

    Returns the queue's answer (None if the write never succeeded), what the
    last failure was, and whether a Ctrl-C arrived meanwhile.

    A run that has ended exists only in this process until this write is
    done. If the worker stopped at the first "database is locked", the task
    would sit in ``running`` until its lease ran out and then be recovered
    as ``lease_expired``: a completed run recorded as abandoned, and run a
    second time if the task has attempts left. So:

    * The write is tried again, with a growing pause, for as long as the
      claim is still this worker's (the keeper goes on extending it).
    * A ``KeyboardInterrupt`` here is put off, once: the write is tried
      again and the caller is told, so the worker stops *after* the outcome
      is stored. Normally the signal handler is in place and no
      ``KeyboardInterrupt`` is raised at all. This is for where it could
      not be installed. A second one is not caught.
    """
    interrupted = False
    pauses = iter(FINISH_RETRY_SECONDS)
    pause = 0.0
    while True:
        try:
            if pause:
                time.sleep(pause)
            finished = queue.finish(
                scope,
                claim.task.id,
                claim.lease_token,
                outcome,
                retry_delay_seconds=retry_delay,
            )
            return finished, "", interrupted
        except KeyboardInterrupt:
            if interrupted:
                raise
            interrupted, pause = True, 0.0
        except StorageError as exc:
            following = next(pauses, None)
            if following is None or keeper.lost:
                return None, exc.message, interrupted
            pause = following
            say(
                f"The outcome of task {claim.task.id} could not be recorded ({exc.message}): "
                f"trying again in {pause:g} s"
            )


def _cleaned(
    outcome: TaskOutcome, execution: Execution, clean: Callable[[str], str]
) -> TaskOutcome:
    """``outcome`` with no secret in the two texts it stores. Each is taken
    whole from the execution again, cleaned, and only then cut to size: a
    text that was cut first could end in the first half of a secret."""
    changes: dict[str, object] = {}
    if outcome.result is not None and execution.result is not None:
        changes["result"] = clean(execution.result)[:MAX_RESULT_CHARS]
    if outcome.error_message:
        changes["error_message"] = clean(execution.error_message or outcome.error_message)[
            :MAX_ERROR_CHARS
        ]
    return outcome.model_copy(update=changes)


def _outcome(execution: Execution) -> TaskOutcome:
    usage = execution.usage
    return TaskOutcome(
        state=execution.state.value,
        execution_id=execution.id,
        # A run that never reached a model call did nothing that could have
        # had an effect: tools only run in answer to a model. Whether that
        # hands the task back is the queue's decision, by the error code:
        # only a cause that passes by itself does (HAND_BACK_CODES).
        attempted=execution.iterations > 0,
        result=None if execution.result is None else execution.result[:MAX_RESULT_CHARS],
        error_code=(execution.error_code or "")[:64],
        error_message=(execution.error_message or "")[:MAX_ERROR_CHARS],
        refused_agent=(execution.refused_agent or "")[:64],
        iterations=execution.iterations,
        tool_calls=execution.tool_calls,
        model_calls=execution.model_calls,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        currency=execution.cost.currency,
        cost=execution.cost.total,
    )


def _ending(task: TaskRecord, outcome: TaskOutcome, *, handed_back: bool = False) -> str:
    if task.status == COMPLETED:
        return f"Task {task.id} completed"
    why = f"{outcome.state}: {outcome.error_code or 'no error code'}"
    if task.error_code == HANDED_BACK_TOO_OFTEN:
        return (
            f"Task {task.id} failed: it was handed back {task.hand_backs} times before a first "
            f"model call ({why}) and is not tried again by itself. "
            f"`vanthor agents retry {task.id}` puts it back in the queue"
        )
    if task.status == "failed" and task.error_code == EFFECT_UNKNOWN:
        return (
            f"Task {task.id} did not complete ({why}) and is not tried again by itself: a "
            "tool call of this run ended without an answer, so what it changed is not known. "
            f"`vanthor agents task {task.id}` shows the call. After looking, `vanthor agents "
            f"retry {task.id} --effects-reviewed` puts the task back in the queue"
        )
    if task.status == "queued" and handed_back:
        return (
            f"Task {task.id} was handed back before its first model call ({why}). It is "
            f"queued again and will be tried after {task.available_at:%Y-%m-%d %H:%M:%S} UTC"
        )
    if task.status == "queued":
        return (
            f"Task {task.id} did not complete ({why}). It has used {task.attempts} of "
            f"{task.max_attempts} attempts and will be tried again after "
            f"{task.available_at:%Y-%m-%d %H:%M:%S} UTC"
        )
    return (
        f"Task {task.id} failed ({why}). It has no attempts left: "
        f"`vanthor agents retry {task.id}` puts it back in the queue"
    )


def _summarize(
    args: argparse.Namespace,
    scope: Scope,
    report: _Report,
    out: TextIO,
    err: TextIO,
    *,
    one_line: bool = False,
) -> None:
    """Print what one start did. ``one_line``: as one line of JSON (a worker
    that loops prints one per look that did something)."""
    if args.json:
        shown = {
            "user_id": scope.user_id,
            "workspace_id": scope.workspace_id,
            "worker": report.worker,
            "tasks": report.tasks,
            "recovered": report.recovered,
            "fired": report.fired,
            "schedule_notices": report.notices,
            "triggered": report.triggered,
            "trigger_notices": report.trigger_notices,
            "over_budget": report.over_budget,
            "held": report.held,
            "problems": report.problems,
            "interrupted": report.interrupted,
        }
        print(json.dumps(shown, indent=None if one_line else 2), file=out)
    else:
        if report.idle:
            print(terminal_safe(f"Nothing is due for {scope}."), file=out)
        # Part of the summary, so shown under --quiet as well: a task that
        # failed while nobody was looking is what the summary is for.
        for lost in report.recovered:
            line = f"{lost['task']}  {lost['agent']}  abandoned (lease_expired) -> {lost['status']}"
            print(terminal_safe(line), file=out)
        for fired in report.fired:
            line = f"{fired['task']}  {fired['agent']}  queued by schedule {fired['schedule']}"
            print(terminal_safe(line), file=out)
        for task in report.tasks:
            code = f" ({task['error_code']})" if task["error_code"] else ""
            line = f"{task['task']}  {task['agent']}  {task['state']}{code} -> {task['status']}"
            print(terminal_safe(line), file=out)
        for queued in report.triggered:
            line = (
                f"{queued['task']}  {queued['agent']}  queued by trigger {queued['trigger']} "
                f"after {queued['after']}"
            )
            print(terminal_safe(line), file=out)
        for held in report.held:
            line = f"{held['task']}  {held['agent']}  waits (not started): {held['message']}"
            print(terminal_safe(line), file=out)
    for problem in report.problems:
        print(indented(f"error: {problem}", "       "), file=err)


# What every further line of a stored text starts with, after its indent.
CONTINUATION_MARK = "| "
# The longest run of spaces a stored text is shown with.
MAX_SPACE_RUN = 8
_SPACE_RUN = re.compile(rf"[ \t]{{{MAX_SPACE_RUN + 1},}}")


def indented(text: str, indent: str) -> str:
    """``text`` made safe for a terminal, with every line after the first
    behind ``indent`` and a visible mark (``| ``).

    For a value that may span lines and is shown among the harness's own
    lines: an objective, an answer, an error message. Three things keep it
    from imitating one of those lines:

    * A line break inside it starts a line that is indented, so it does not
      start where the harness's lines start.
    * That line begins with the mark, which no line of the harness has. An
      indent alone is not enough: the text can bring its own spaces, and a
      reader can't tell eight of the harness's from eight of the text's.
    * A long run of spaces or tabs is cut to ``MAX_SPACE_RUN`` spaces. Padded
      to the width of the terminal, a single line wraps, and what follows
      the padding would stand at the left edge like a line of its own.

    The text is changed only on the screen: ``--json`` prints it as stored.
    """
    safe = _SPACE_RUN.sub(" " * MAX_SPACE_RUN, terminal_safe(text, keep="\n\t"))
    first, *rest = safe.split("\n")
    return "\n".join([first, *(f"{indent}{CONTINUATION_MARK}{line}" for line in rest)])
