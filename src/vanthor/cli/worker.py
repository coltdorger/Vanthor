"""``vanthor agents run-due``: the worker that runs queued tasks (ADR-0020).

A background agent, in VANTHOR, is not a process that stays up. It is a
queue in the database and this command, which a person starts in the
foreground or hands to cron or Task Scheduler. Each time it is started it
takes back the tasks of workers that died, runs the tasks that are due, one
after the other, and exits. It opens no socket and leaves nothing running.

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
"""

from __future__ import annotations

import argparse
import json
import secrets
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, TextIO

from pydantic import ValidationError

from vanthor.cli import security
from vanthor.cli.approval import NON_INTERACTIVE, PREAPPROVED
from vanthor.cli.interrupt import EXIT_INTERRUPTED, InterruptHandler, handling_interrupts
from vanthor.config.settings import Settings
from vanthor.context.builder import DEFAULT_SYSTEM_PROMPT, ContextBuilder
from vanthor.core.errors import StorageError
from vanthor.gateway.accounting import PriceTable
from vanthor.gateway.provider import ModelProvider
from vanthor.memory import AuditLog, Retriever
from vanthor.memory.agents import (
    COMPLETED,
    DEFAULT_LEASE_SECONDS,
    DEFAULT_RETRY_DELAY_SECONDS,
    MAX_ERROR_CHARS,
    MAX_LEASE_SECONDS,
    MAX_RESULT_CHARS,
    MIN_LEASE_SECONDS,
    AgentConfig,
    AgentRecord,
    Claim,
    TaskOutcome,
    TaskQueue,
    TaskRecord,
)
from vanthor.memory.sqlite_agents import SQLiteAgentStore, has_agent_tables
from vanthor.memory.store import Scope
from vanthor.memory.usage import SpendingLedger
from vanthor.observability.events import ConsoleSink, EventBus, JsonlSink, terminal_safe
from vanthor.runtime.agent import AgentRuntime
from vanthor.runtime.execution import CancellationToken, Execution, ExecutionLimits
from vanthor.security.policy import ApprovalRequest, ApprovalResponse, PermissionPolicy
from vanthor.security.secrets import SecretBroker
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


class RunUnavailable(Exception):
    """A task's run can't be set up. Nothing was claimed and nothing ran."""


@dataclass(frozen=True)
class RunParts:
    """Everything one run needs that the ``run`` command already knows how
    to build: the provider and the workspace's controls. Built by
    ``cli/main.py``, once per task, so that a task meets the policy, the
    budget and the plugins as they are when it starts."""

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


# Why nothing may start, or None. Built by ``cli/main.py`` over the stop
# file: this module is handed the question, never the path.
StopReason = Callable[[], str | None]


class OpenRun(Protocol):
    def __call__(self, settings: Settings, err: TextIO, *, announce: bool) -> RunParts: ...


class BackgroundApprover:
    """The approver of a run nobody is watching.

    It never asks. A tool the operator approved for this agent beforehand is
    approved, and recorded as ``preapproved``. Everything else is declined
    and recorded as ``non_interactive``: the tool call fails, the model is
    told so, and the run goes on within its limits.
    """

    def __init__(self, preapproved: Iterable[str] = ()) -> None:
        self._preapproved = frozenset(preapproved)

    async def request(self, request: ApprovalRequest) -> ApprovalResponse:
        if request.tool_name in self._preapproved:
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
    busy) is tried again at the next one.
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
        self._done.set()
        # A beat in flight is over within the database's busy timeout.
        self._thread.join(timeout=30)

    def _beat(self) -> None:
        while not self._done.wait(self._interval):
            try:
                held = self._queue.heartbeat(
                    self._scope,
                    self._claim.task.id,
                    self._claim.lease_token,
                    lease_seconds=self._lease,
                )
            except StorageError:
                continue
            if not held:
                self.lost = True
                self._token.interrupt(
                    "this worker no longer holds the task's lease", source=LEASE_LOST_SOURCE
                )
                return


def open_store(path: Path) -> SQLiteAgentStore:
    """The one place the CLI chooses the agent and queue backend."""
    return SQLiteAgentStore(path)


def add_parser(actions: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    due = actions.add_parser(
        "run-due",
        help="run the queued tasks that are due, one after the other, and exit. Asks nothing: "
        "made to be started by cron or Task Scheduler",
    )
    due.add_argument("--agent", metavar="ID", help="only this agent's tasks")
    due.add_argument(
        "--max-tasks",
        type=int,
        default=DEFAULT_MAX_TASKS,
        metavar="N",
        help=f"stop after N tasks (default {DEFAULT_MAX_TASKS}): the rest wait for the next start",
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
        f"when it has attempts left (default {DEFAULT_RETRY_DELAY_SECONDS:g})",
    )
    due.add_argument("--events-file", type=Path, help="also write JSONL events to this file")
    due.add_argument("--quiet", action="store_true", help="print only the summary")
    due.add_argument("--json", action="store_true", help="print a JSON summary")


@dataclass
class _Report:
    worker: str
    tasks: list[dict[str, object]] = field(default_factory=list)
    recovered: list[dict[str, object]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    interrupted: bool = False

    @property
    def failed(self) -> bool:
        return bool(self.problems) or any(task["status"] != COMPLETED for task in self.tasks)


def run_due(
    args: argparse.Namespace,
    settings: Settings,
    out: TextIO,
    err: TextIO,
    *,
    open_run: OpenRun,
    stop_reason: Callable[[], str | None],
) -> int:
    if not 1 <= args.max_tasks <= MAX_TASKS:
        print(f"error: --max-tasks must be between 1 and {MAX_TASKS}", file=err)
        return EXIT_USAGE
    if not MIN_LEASE_SECONDS <= args.lease_seconds <= MAX_LEASE_SECONDS:
        print(
            f"error: --lease-seconds must be between {MIN_LEASE_SECONDS:g} and "
            f"{MAX_LEASE_SECONDS:g}",
            file=err,
        )
        return EXIT_USAGE
    if not 0 <= args.retry_delay <= 7 * 24 * 3600:
        print("error: --retry-delay must be between 0 seconds and 7 days", file=err)
        return EXIT_USAGE
    verbose = not args.quiet and not args.json
    report = _Report(worker=f"wrk_{secrets.token_hex(6)}")

    def say(text: str) -> None:
        if verbose:
            print(terminal_safe(f"[WORKER] {text}"), file=err)

    path, scope = settings.database_path(), settings.scope()
    if has_agent_tables(path):
        # Looking for work must not create a database: with none there is
        # no agent, so there is nothing to do.
        queue = open_store(path)
        try:
            _work(args, settings, scope, queue, report, say, err, open_run, stop_reason)
        except StorageError as exc:
            report.problems.append(exc.message)
    _summarize(args, scope, report, out, err)
    if report.interrupted:
        return EXIT_INTERRUPTED
    return EXIT_FAILED if report.failed else EXIT_OK


def _work(
    args: argparse.Namespace,
    settings: Settings,
    scope: Scope,
    queue: SQLiteAgentStore,
    report: _Report,
    say: Callable[[str], None],
    err: TextIO,
    open_run: OpenRun,
    stop_reason: Callable[[], str | None],
) -> None:
    verbose = not args.quiet and not args.json
    # A claim that is lost to another worker is not a task run, so the loop
    # is bounded on its own, not only by the tasks it runs.
    for _ in range(args.max_tasks * 3 + 10):
        if len(report.tasks) >= args.max_tasks or report.interrupted:
            return
        stopped = stop_reason()
        if stopped is not None:
            # Before anything is claimed: what is queued stays queued.
            report.problems.append(f"nothing was claimed: {stopped}")
            return
        for lost in queue.recover_expired(scope):
            what = "back in the queue" if lost.requeued else "failed: it has no attempts left"
            say(
                f"Task {lost.task.id} of agent {lost.task.agent_id} was taken back from worker "
                f"{lost.worker}, whose lease ran out ({what})"
            )
            report.recovered.append(
                {"task": lost.task.id, "agent": lost.task.agent_id, "status": lost.task.status}
            )
        due = queue.next_due(scope, agent_id=args.agent)
        if due is None:
            return
        agent = queue.get_agent(scope, due.agent_id)
        if agent is None or agent.status != "enabled":
            continue  # changed since it was looked up: look again
        try:
            parts = open_run(_agent_settings(settings, agent), err, announce=verbose)
        except RunUnavailable as exc:
            # Nothing was claimed, so the task is still queued, untouched.
            # The same problem would meet the next task, so this worker
            # stops and says why, and its exit code says it too.
            security.close_plugin_hosts()
            report.problems.append(
                f"task {due.id} of agent {agent.id} was not started and is still queued: {exc}"
            )
            return
        try:
            claim = queue.claim(
                scope,
                due.id,
                worker=report.worker,
                agent_revision=agent.revision,
                lease_seconds=args.lease_seconds,
            )
            if claim is None:
                continue  # another worker took it, or its agent changed
            say(
                f"Claimed task {claim.task.id} for agent {agent.id} "
                f"(attempt {claim.task.attempts} of {claim.task.max_attempts})"
            )
            _run_claim(args, settings, scope, queue, claim, parts, report, say, err, stop_reason)
        finally:
            # A task's plugin host processes end with the task (ADR-0019).
            security.close_plugin_hosts()
    report.problems.append("stopped: too many claims were lost to other workers")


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


def system_prompt(config: AgentConfig) -> str:
    """The system prompt of an agent's runs: the harness's own, then what
    the operator wrote for this agent. The harness's rules come first and
    are never replaced."""
    if not config.instructions.strip():
        return DEFAULT_SYSTEM_PROMPT
    return f"{DEFAULT_SYSTEM_PROMPT}\n\nYour standing instructions:\n{config.instructions.strip()}"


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
) -> None:
    verbose = not args.quiet and not args.json
    task, config = claim.task, claim.agent.config
    known = set(parts.registry.names())
    missing = sorted(set(config.tools) - known)
    if missing:
        say(
            f"Agent {claim.agent.id} names {', '.join(missing)}, which is not a tool of {scope} "
            "any more: the run goes on without it"
        )
    events = EventBus()
    if verbose:
        events.add(ConsoleSink(err))
    if args.events_file:
        events.add(JsonlSink(args.events_file))
    token = CancellationToken()
    keeper = LeaseKeeper(queue, scope, claim, token, lease_seconds=args.lease_seconds)
    try:
        runtime = AgentRuntime(
            provider=parts.provider,
            registry=parts.registry,
            policy=parts.policy,
            approver=BackgroundApprover(config.preapproved),
            audit=parts.audit,
            audit_key=parts.audit_key,
            model=parts.model,
            limits=limits_of(config),
            events=events,
            prices=parts.prices,
            context=ContextBuilder(
                system_prompt=system_prompt(config), budget=settings.context_budget()
            ),
            knowledge=parts.knowledge,
            spending=parts.spending,
            stop_check=stop_reason,
            secrets=parts.broker,
        )
        with keeper, handling_interrupts(InterruptHandler(token, err, announce=verbose)):
            execution = runtime.run_sync(
                task.objective,
                agent_id=claim.agent.id,
                user_id=scope.user_id,
                workspace_id=scope.workspace_id,
                tools=frozenset(config.tools) & known,
                cancel=token,
            )
        outcome = _outcome(execution)
    except Exception as exc:
        # The runtime does not raise for a run that failed. Whatever this
        # is, the task must not be left to wait for its lease: it is
        # reported as a failed attempt, in the harness's words only.
        outcome = TaskOutcome(
            state="failed",
            error_code="worker_error",
            error_message=f"the worker failed while running the task ({type(exc).__name__})",
        )
    report.interrupted = token.source == "interrupt"
    finished = queue.finish(
        scope, task.id, claim.lease_token, outcome, retry_delay_seconds=args.retry_delay
    )
    entry: dict[str, object] = {
        "task": task.id,
        "agent": claim.agent.id,
        "run": claim.run,
        "execution_id": outcome.execution_id or None,
        "state": outcome.state,
        "error_code": outcome.error_code or None,
        "recorded": finished.accepted,
    }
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
    entry["status"] = finished.task.status
    report.tasks.append(entry)
    say(_ending(finished.task, outcome))


def _outcome(execution: Execution) -> TaskOutcome:
    usage = execution.usage
    return TaskOutcome(
        state=execution.state.value,
        execution_id=execution.id,
        # A run that never reached a model call did nothing that could have
        # had an effect: tools only run in answer to a model.
        attempted=execution.iterations > 0,
        result=None if execution.result is None else execution.result[:MAX_RESULT_CHARS],
        error_code=(execution.error_code or "")[:64],
        error_message=(execution.error_message or "")[:MAX_ERROR_CHARS],
        iterations=execution.iterations,
        tool_calls=execution.tool_calls,
        model_calls=execution.model_calls,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        currency=execution.cost.currency,
        cost=execution.cost.total,
    )


def _ending(task: TaskRecord, outcome: TaskOutcome) -> str:
    if task.status == COMPLETED:
        return f"Task {task.id} completed"
    why = f"{outcome.state}: {outcome.error_code or 'no error code'}"
    if task.status == "queued" and not outcome.attempted:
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
    args: argparse.Namespace, scope: Scope, report: _Report, out: TextIO, err: TextIO
) -> None:
    if args.json:
        shown = {
            "user_id": scope.user_id,
            "workspace_id": scope.workspace_id,
            "worker": report.worker,
            "tasks": report.tasks,
            "recovered": report.recovered,
            "problems": report.problems,
            "interrupted": report.interrupted,
        }
        print(json.dumps(shown, indent=2), file=out)
    else:
        if not report.tasks and not report.problems:
            print(terminal_safe(f"Nothing is due for {scope}."), file=out)
        for task in report.tasks:
            code = f" ({task['error_code']})" if task["error_code"] else ""
            line = f"{task['task']}  {task['agent']}  {task['state']}{code} -> {task['status']}"
            print(terminal_safe(line), file=out)
    for problem in report.problems:
        print(terminal_safe(f"error: {problem}", keep="\n"), file=err)
