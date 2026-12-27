"""The agent runtime and its bounded iterative loop (VAN-015, VAN-016).

One call to :meth:`AgentRuntime.run` drives one execution:

1. Create an execution record and enter ``RUNNING``. With a session store,
   load the session's earlier messages and put them before the objective.
2. Loop, bounded by iteration, tool-call, token, cost and wall-clock limits:
   a. Assemble context (``ContextBuilder``).
   b. Invoke the provider, with controlled retries for transient errors.
   c. Validate the normalized response.
   d. If the model requested tools, enter ``AWAITING_TOOL`` and, for each call:
      reject duplicate IDs, validate name and arguments, evaluate the
      permission policy, request approval if needed, execute with a timeout,
      and capture the result or error.
   e. Append the tool results to context and return to ``RUNNING``.
   f. Otherwise, take the text as the final answer, save the turn to the
      session store if there is one, and enter ``COMPLETED``.
3. Every step is emitted as a structured event; the record is returned.

Design notes:

* **The model is untrusted.** Every response is checked, and a bad tool call
  becomes an error *result* the model can recover from. Only harness-level
  failures (provider down, malformed response, limits) end an execution.
* **Every exit path goes through** :meth:`_finish`, so the execution always
  lands in exactly one terminal state with a matching event. That includes
  the paths nobody planned for: anything unexpected that escapes the loop is
  caught in :meth:`run` and ends the execution as ``FAILED`` with the code
  ``internal_error``. A bug in the harness must not leave a record that says
  ``RUNNING`` forever.
* **Every model call is accounted for, or counted as unknown.** A response is
  recorded in the usage ledger. A call that may have cost something without
  becoming a response (a cut stream, a lost or unusable answer) is recorded
  as unmetered, which makes the cost of a priced model unknown instead of
  too low (ADR-0012).
* **Streaming changes how a response arrives, not what happens to it.** With
  ``stream=True`` and a provider that can stream, step 2b consumes the stream
  and emits ``model.delta`` events as text arrives. The stream is folded into
  the same ``ModelResponse`` ``complete()`` returns, so steps 2c to 2f are one
  code path either way (ADR-0013).
* **Knowledge is retrieved once, and it is data.** With ``knowledge=`` set,
  the objective is used to look up stored project knowledge before the first
  model call. The chunks go to the context builder, which shows them to the
  model as delimited, untrusted reference data. They are never added to the
  conversation, never saved, and nothing in them is read by the harness: the
  tools, the policy and the limits of a run are fixed before retrieval
  happens and no code path leads from retrieved text to any of them. If the
  optional semantic layer is unavailable the run continues on lexical search
  and says so in an event (ADR-0017).
* **Sessions are loaded once and saved once.** With ``sessions=`` set, a run
  starts from the stored conversation and appends its own messages in one
  transaction when it completes. A run that ends any other way saves nothing,
  so stored history never ends in a half-finished turn. A storage failure at
  either end fails the run instead of quietly running without its history or
  reporting success for a turn that was not kept (ADR-0016).
* **Storage never runs on the event loop.** A store's calls block (a SQLite
  writer waits up to five seconds for another process), and the event loop
  is what enforces the wall-clock limit and cancellation. Loading, saving
  and retrieval each run in a worker thread. A save that has started can't
  be recalled, so the run waits for its outcome even when it is being
  cancelled, and the record says truthfully whether the turn was stored.
* **A decision that can't be recorded isn't acted on.** With ``audit=`` set,
  every policy decision and every approval is appended to the audit log
  before the tool runs. If the record can't be written, the call gets an
  ``audit_unavailable`` error result instead of running. The record holds the
  tool's name and a keyed digest of its arguments, never the arguments, and
  no free text the model chose (ADR-0018).
* **A workspace's budget is reserved, then settled.** With ``spending=`` set,
  a run asks the ledger for admission before anything else. What it is
  granted becomes its ``max_cost``. However the run ends, it reports what it
  used. A run the ledger refuses, or that the ledger can't be asked about,
  makes no model call (ADR-0018, slice 2).
* **A cost limit is asked about before a model call.** With ``max_cost``
  set (the run's own, or what a budget's reservation left it), the runtime
  computes the most the next call can cost and does not make a call that
  could take the run past the limit. The comparison after each call is
  still made: it is what catches a provider that reports more than it was
  asked for (ADR-0012 and ADR-0018, as amended for B10).
* **A tool whose call ended without an answer is not run again on a
  model's word.** A timeout says the harness stopped waiting, not that
  nothing happened. After a call of a tool that changes something ended
  that way (or was told to this run as having ended that way in an earlier
  run of its task), another call of that tool needs a person's yes, given
  in person. Where nobody can be asked it is refused (``effect_unknown``).
  A tool that declares itself safe to repeat is exempt. With an
  ``effects`` log, every call of a tool that changes something is written
  down before its handler starts and closed when it answered, so a process
  that dies inside one leaves a record that says so (ADR-0031).
* **A run can be stopped from outside, three ways.** A cancelled token is
  seen between steps. An *interrupted* token (Ctrl-C) also abandons the
  model call or tool the run is waiting for. ``stop_check`` is a question
  the harness asks before every model call and every tool call ("has a
  person asked for everything to stop?"). All three end the run as
  ``CANCELLED``, with its events, its usage and an audit record, and a
  cancelled run saves no session.
* **Secrets are handed over, never fetched.** With ``secrets=`` set, a tool
  whose policy decision carries the ``secrets`` capability gets the values
  its workspace mapped, for that one call. Every value handed out during a
  run is removed from every tool result of that run before the result goes
  anywhere: events, the conversation, the session.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import re
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from re import fullmatch
from secrets import token_bytes
from types import MappingProxyType

from vanthor.context.builder import ContextBuilder
from vanthor.core.errors import (
    AccountingError,
    AgentBudgetExceeded,
    AssignmentBudgetExceeded,
    AssignmentBudgetHeld,
    BudgetExceeded,
    InvalidModelResponse,
    ProviderError,
    SessionConflict,
    StorageError,
)
from vanthor.core.messages import Message, ToolCall, ToolResult, Usage
from vanthor.gateway.accounting import CostReport, ModelUsage, PriceTable, format_money
from vanthor.gateway.provider import ModelProvider, ModelRequest, ModelResponse, StopReason
from vanthor.gateway.routing import RoutingProvider, candidate_models, output_token_cap
from vanthor.gateway.streaming import StreamAccumulator, StreamingModelProvider, TextDelta
from vanthor.memory.audit import (
    APPROVAL_DECLINED,
    APPROVAL_GRANTED,
    ARGUMENT_KEY_BYTES,
    POLICY_ALLOWED,
    POLICY_DENIED,
    RUN_CANCELLED,
    TOOL_REJECTED,
    AuditEntry,
    AuditLog,
    arguments_digest,
)
from vanthor.memory.delegated import DelegatedResult
from vanthor.memory.effects import (
    EFFECT_UNKNOWN,
    EFFECT_UNRECORDED,
    NO_ANSWER_CODES,
    EffectLog,
    EffectStart,
)
from vanthor.memory.redaction import clean_message
from vanthor.memory.retrieval import Retriever
from vanthor.memory.store import IDENTIFIER_PATTERN, Scope, SessionRecord, SessionStore
from vanthor.memory.usage import Reservation, RunRecord, RunUsage, SpendingLedger, UsageLine
from vanthor.observability.events import Event, EventBus, EventType
from vanthor.runtime.execution import (
    CancellationToken,
    Execution,
    ExecutionLimits,
    ToolRun,
    new_id,
)
from vanthor.runtime.state import ExecutionState
from vanthor.security.policy import (
    INTERACTIVE,
    ApprovalRequest,
    ApprovalResponse,
    Approver,
    Decision,
    DenyingApprover,
    PermissionPolicy,
    PolicyDecision,
    PolicyRequest,
)
from vanthor.security.secrets import MIN_SECRET_CHARS, SecretBroker, redact
from vanthor.tools.base import NO_SECRETS, TOOL_NAME_PATTERN, SecretValue, Tool, ToolContext
from vanthor.tools.registry import ExecutionOutcome, ToolRegistry

_S = ExecutionState

# The code of an execution that ended because the harness itself failed.
INTERNAL_ERROR = "internal_error"
# What an ``audit.failed`` event names when the record that could not be
# written is the row of a tool call that may change something (ADR-0031).
EFFECT_RECORD = "tool.effect"
# The error result of a tool call whose decision could not be written to the
# audit log, and so was not carried out.
AUDIT_UNAVAILABLE = "audit_unavailable"
# Who the audit log names for a decision the policy made during a run.
RUNTIME_ACTOR = "runtime"
# A tool call ID a provider would plausibly mint. An ID is the model's (or
# the provider's) text. The audit log stores it only if it looks like this,
# and a marker and a hash of it otherwise.
_RECORDABLE_CALL_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
UNRECORDABLE_PREFIX = "unrecognized:sha256:"
# The error code of a run that a stop check ended (a stop file, for the CLI).
STOPPED = "stopped"
STOP_SOURCE = "stop_file"
# How often the stop check is asked while a tool is running.
STOP_POLL_SECONDS = 0.25
# Added to the size of a request in bytes to bound the input tokens of a
# model call nobody saw the usage of: room for what a provider adds around
# the request (a chat template, its own instructions for tool use).
LOST_CALL_TOKEN_ALLOWANCE = 2048
# What a stop check is: asked before every model call and every tool call,
# it returns why everything must stop, or None. It is the harness's own
# question to its operator. Nothing a model produces is passed to it.
StopCheck = Callable[[], str | None]


class _Terminate(Exception):
    """Internal signal: end the execution in ``state``."""

    def __init__(self, state: ExecutionState, code: str, message: str) -> None:
        super().__init__(message)
        self.state, self.code, self.message = state, code, message


class _Interrupt:
    """Turns ``CancellationToken.interrupt()`` into a cancellation of the run's
    own task, and knows afterwards that it was the one who did it.

    A task that is cancelled from outside must stay cancelled: the caller
    asked for it and expects ``CancelledError``. A task this object cancelled
    is different. Nobody outside asked, so ``run()`` takes the cancellation
    back (``uncancel``) and returns the execution record normally, the way
    ``asyncio.timeout`` turns its own cancellation into a ``TimeoutError``.
    """

    def __init__(self, task: asyncio.Task[object] | None) -> None:
        self._task = task
        self.active = True
        self._fired = False

    def fire(self) -> None:
        """Runs on the event loop. Does nothing once the run is past the
        point where it can be interrupted."""
        if self.active and not self._fired and self._task is not None and not self._task.done():
            self._fired = True
            self._task.cancel()

    def absorb(self) -> bool:
        """True if the cancellation being handled is this object's, and only
        this object's. It is then withdrawn."""
        if not self._fired or self._task is None:
            return False
        self._fired = False
        return self._task.uncancel() == 0


class AgentRuntime:
    def __init__(
        self,
        *,
        provider: ModelProvider,
        registry: ToolRegistry,
        policy: PermissionPolicy,
        model: str = "default",
        limits: ExecutionLimits | None = None,
        approver: Approver | None = None,
        context: ContextBuilder | None = None,
        events: EventBus | None = None,
        prices: PriceTable | None = None,
        stream: bool = False,
        sessions: SessionStore | None = None,
        knowledge: Retriever | None = None,
        audit: AuditLog | None = None,
        audit_key: bytes | None = None,
        spending: SpendingLedger | None = None,
        stop_check: StopCheck | None = None,
        secrets: SecretBroker | None = None,
        clean_context: Callable[[str], str] | None = None,
        effects: EffectLog | None = None,
    ) -> None:
        self._provider = provider
        self._registry = registry
        self._policy = policy
        self._model = model
        self._limits = limits or ExecutionLimits()
        self._approver = approver or DenyingApprover()
        self._context = context or ContextBuilder()
        self.events = events or EventBus()
        # No table means no prices are known, so costs are reported as unknown.
        self._prices = prices or PriceTable()
        # Ask for streamed responses when the provider can stream. A provider
        # that can't is called with complete(), exactly as without this flag.
        self._stream = stream
        # With a store, every run loads its session's history first and saves
        # its own turn when it completes. Without one nothing is persisted.
        self._sessions = sessions
        # With a retriever, every run looks up stored project knowledge for
        # its objective and shows the model what it finds, as reference data.
        self._knowledge = knowledge
        # With an audit log, every policy decision and approval is recorded
        # before it takes effect, and a tool call that can't be recorded is
        # not run.
        self._audit = audit
        # The key for the digest of a call's arguments in an audit record
        # (vanthor.memory.audit.arguments_digest). Without one, a key that exists only in
        # this object is used: the digests are then unlinkable to anything
        # once the process ends, which is the safe direction to fail in.
        if audit_key is not None and len(audit_key) < ARGUMENT_KEY_BYTES:
            raise ValueError(f"audit_key must be at least {ARGUMENT_KEY_BYTES} bytes")
        self._audit_key = audit_key if audit_key is not None else token_bytes(ARGUMENT_KEY_BYTES)
        self._sequence: dict[str, int] = {}
        # With a spending ledger, every run is admitted by it first and
        # reports its usage to it last. Without one, only the run's own
        # limits apply.
        self._spending = spending
        self._stop_check = stop_check
        # With a broker, a tool whose decision carries the ``secrets``
        # capability is handed what its workspace mapped. Without one no
        # tool is handed anything.
        self._secrets = secrets
        self._clean_context = clean_context
        # Every secret value handed out during a run, per execution, so that
        # it can be removed from that run's tool results. Kept here and not
        # on the execution record, which callers print and serialize.
        self._handed: dict[str, set[str]] = {}
        # For every model call of a run whose usage is not known, the most
        # it can have cost, or None when that can't be said (ADR-0018,
        # section 11). What the run reports to the spending ledger when its
        # cost is unknown is built from these.
        self._worst_cases: dict[str, list[Decimal | None]] = {}
        # Where the calls of tools that change something are written down
        # before they start (ADR-0031). None: nothing is stored, and the
        # rule within one run holds all the same, from what the run saw.
        self._effects = effects
        # For each run in flight: the tools whose call ended without an
        # answer, with the harness's sentence about that call.
        self._unknown: dict[str, dict[str, str]] = {}
        # What each run in flight was admitted with by the spending ledger:
        # read when a cost limit turns out to have no room for a first call.
        self._reservations: dict[str, Reservation] = {}

    # ================================================================ public API
    async def run(
        self,
        objective: str,
        *,
        agent_id: str = "default",
        session_id: str | None = None,
        session_revision: str | None = None,
        user_id: str = "local",
        workspace_id: str = "personal",
        tools: frozenset[str] | None = None,
        limits: ExecutionLimits | None = None,
        cancel: CancellationToken | None = None,
        delegated: Sequence[DelegatedResult] = (),
        unknown_outcomes: Mapping[str, str] | None = None,
    ) -> Execution:
        """Run one objective to a terminal state. Never raises for runtime
        failures; inspect ``execution.state`` and ``execution.error_code``.

        ``session_revision`` is the revision of the session the caller last
        saw (``NO_REVISION``: there was none). If the stored session has
        another, the run fails as ``session_conflict`` before the model is
        asked: the objective was written about a conversation that is no
        longer the one it would be added to. None: the caller names none.

        ``delegated`` is what other agents answered for this run's task
        (ADR-0021). The runtime shows it to the model as untrusted data and
        does nothing else with it: it does not know where it came from.

        ``unknown_outcomes`` names tools of which an earlier run of the
        same task left a call without an answer, each with the caller's
        sentence about it (ADR-0031). The run starts as if it had seen
        those calls end that way itself."""
        if not objective.strip():
            raise ValueError("objective must not be empty")
        if session_revision is not None and self._sessions is None:
            raise ValueError("a session revision needs a session store to compare it with")
        # CLI entry points reject earlier. Embedded callers can supply the
        # same cleaner. Never publish the rejected text in execution.created.
        rejected = self._clean_context is not None and self._clean_context(objective) != objective
        if rejected:
            objective = "[prompt withheld]"
        available = frozenset(self._registry.names()) if tools is None else tools
        execution = Execution(
            objective=objective,
            agent_id=agent_id,
            session_id=session_id or new_id("ses"),
            user_id=user_id,
            workspace_id=workspace_id,
            model=self._model,
            provider=self._provider.name,
            available_tools=available,
            limits=limits or self._limits,
            cost=self._prices.cost_of(()),
            delegated=tuple(delegated),
        )
        if unknown_outcomes:
            self._unknown[execution.id] = dict(unknown_outcomes)
        token = cancel or CancellationToken()
        self._emit(
            execution,
            EventType.EXECUTION_CREATED,
            session_id=execution.session_id,
            agent_id=agent_id,
            objective=objective,
            tools=sorted(available),
            limits=execution.limits.model_dump(mode="json"),
        )
        execution.messages.append(Message.user(objective))
        if execution.delegated:
            # Which answers this run is shown, and how much of each: never
            # the text. `vanthor agents task` prints a child's answer.
            self._emit(
                execution,
                EventType.DELEGATED_RESULTS,
                results=[
                    {
                        "task": result.task_id,
                        "agent": result.agent_id,
                        "status": result.status,
                        "chars": len(result.result or ""),
                        # The check of that answer, as the run is shown it:
                        # the word the harness read, never the reason.
                        **(
                            {}
                            if result.verification is None
                            else {
                                "verdict": result.verification.verdict,
                                "checked_by_task": result.verification.task_id,
                            }
                        ),
                        **({"to_check": True} if result.to_check else {}),
                        # That this answer and another were marked as not
                        # agreeing (section 18): the number and the kind.
                        **(
                            {"conflict": result.conflict, "conflict_kind": result.conflict_kind}
                            if result.conflict
                            else {}
                        ),
                    }
                    for result in execution.delegated
                ],
            )
        self._transition(execution, _S.RUNNING)

        # From here until the run has reached its end, an interrupt of the
        # token cancels this task. The wake-up is scheduled on the loop, so
        # interrupt() itself may be called from a signal handler or a thread.
        loop = asyncio.get_running_loop()
        interrupt = _Interrupt(asyncio.current_task())

        def wake() -> None:
            with contextlib.suppress(RuntimeError):  # the loop is already closed
                loop.call_soon_threadsafe(interrupt.fire)

        unsubscribe = token.subscribe(wake)
        try:
            try:
                async with asyncio.timeout(execution.limits.timeout_seconds) as deadline:
                    self._check_cancel(execution, token, stop=True)
                    if rejected:
                        raise _Terminate(
                            _S.FAILED, "credential_in_prompt", "prompt contains a known credential"
                        )
                    await self._reserve_spending(execution)
                    await self._load_session(execution, session_revision)
                    await self._retrieve_knowledge(execution)
                    await self._loop(execution, token)
            except _Terminate as stop:
                self._finish(execution, stop.state, stop.code, stop.message)
            except TimeoutError as exc:
                if deadline.expired():
                    self._limit(execution, "timeout", f"{execution.limits.timeout_seconds:g}s")
                    self._finish(
                        execution,
                        _S.TIMED_OUT,
                        "timeout",
                        f"execution exceeded {execution.limits.timeout_seconds:g}s",
                    )
                else:
                    # A TimeoutError from deeper code is a bug, not the limit.
                    self._abort(execution, exc)
            except asyncio.CancelledError:
                reason = (token.reason if token.cancelled else None) or "task cancelled"
                self._finish(execution, _S.CANCELLED, "cancelled", reason)
                if not interrupt.absorb():
                    raise
        except Exception as exc:
            # The last resort. Nothing above is supposed to let an exception
            # out, and this is here for the day something does (including a
            # failure inside _finish itself): the caller still gets a record
            # in a terminal state and the event log still gets its last event.
            self._abort(execution, exc)
        finally:
            interrupt.active = False
            unsubscribe()
            try:
                await self._after_run(execution, token)
            finally:
                self._sequence.pop(execution.id, None)
                self._handed.pop(execution.id, None)
                self._worst_cases.pop(execution.id, None)
                self._reservations.pop(execution.id, None)
                self._unknown.pop(execution.id, None)
        return execution

    async def _after_run(self, execution: Execution, token: CancellationToken) -> None:
        """What a run owes after it has ended, however it ended.

        A cancelled run gets its audit record, and a run that was admitted by
        the spending ledger reports what it used. Neither can change the
        outcome any more, so nothing here raises, except a cancellation of
        the task from outside, which is passed on once the ledger write that
        may be in flight has ended.
        """
        if execution.state is _S.CANCELLED:
            if execution.cancel_source is None:
                execution.cancel_source = (token.source if token.cancelled else None) or "task"
            # Only a short word chosen by the harness: the reason text can be
            # a caller's, and the log is forever.
            await self._record(execution, RUN_CANCELLED, source=execution.cancel_source)
        await self._settle_spending(execution)

    def run_sync(self, objective: str, **kwargs: object) -> Execution:
        """Convenience wrapper for synchronous callers such as the CLI."""
        return asyncio.run(self.run(objective, **kwargs))  # type: ignore[arg-type]

    # ================================================================ the loop
    async def _loop(self, execution: Execution, cancel: CancellationToken) -> None:
        limits = execution.limits
        while True:
            self._check_cancel(execution, cancel, stop=True)
            if execution.iterations >= limits.max_iterations:
                self._limit(execution, "max_iterations", str(limits.max_iterations))
                raise _Terminate(
                    _S.BUDGET_EXHAUSTED,
                    "max_iterations",
                    f"reached the maximum of {limits.max_iterations} iterations",
                )
            # The turn is counted where its model is asked (_invoke_model),
            # after the question whether the call fits the cost limit: a
            # run that was refused its first call made no turn at all.
            response = await self._invoke_model(execution, cancel)
            execution.messages.append(response.message)
            self._check_tokens(execution)
            self._check_cost(execution)
            self._check_cancel(execution, cancel)

            calls = response.message.tool_calls
            if response.stop_reason is StopReason.MAX_TOKENS:
                # A cut-off answer is not a finished answer: never report it
                # as COMPLETED. And a tool call in a cut-off answer is not a
                # finished request: what arrived of it can be valid and
                # still not be what the model was writing (arguments that
                # lost their last fields, or "{}"). So no tool of such an
                # answer reaches the policy or runs, whichever provider sent
                # it (ADR-0024, decision 46).
                detail = (
                    f": {len(calls)} tool call(s) in the cut-off answer were not run"
                    if calls
                    else ""
                )
                raise _Terminate(
                    _S.FAILED,
                    "output_truncated",
                    f"the model hit its output token limit before finishing{detail}",
                )
            if not calls:
                text = (response.message.text or "").strip()
                if not text:
                    raise _Terminate(
                        _S.FAILED, InvalidModelResponse.code, "model returned no text and no tools"
                    )
                execution.result = text
                # Saved before the run is declared complete: "completed" on a
                # persisted run means the turn is in the session.
                await self._save_session(execution)
                self._finish(execution, _S.COMPLETED)
                return

            if response.stop_reason is not StopReason.TOOL_USE:
                raise _Terminate(
                    _S.FAILED,
                    InvalidModelResponse.code,
                    "model returned tool calls without a tool_use stop reason",
                )
            self._transition(execution, _S.AWAITING_TOOL)
            results = [await self._handle_tool_call(execution, call, cancel) for call in calls]
            execution.messages.append(Message.tool(tuple(results)))
            self._emit(execution, EventType.CONTEXT_APPENDED, count=len(results))
            self._transition(execution, _S.RUNNING)

    # ================================================================ spending
    async def _reserve_spending(self, execution: Execution) -> None:
        """Ask the spending ledger to admit this run, before anything is spent.

        What the ledger grants becomes the run's ``max_cost``: the smallest
        of the run's own limit and what the workspace's budgets have left.
        A refusal ends the run as ``BUDGET_EXHAUSTED``. A ledger that can't
        be asked ends it as ``FAILED``: running without the budget check
        would be running without the budget.

        The write runs in a worker thread and can't be recalled. If the run
        is cancelled while it is in flight, this waits for it, so the run
        knows whether it holds a reservation it must settle.
        """
        if self._spending is None:
            return
        ledger, scope = self._spending, self._session_scope(execution)
        currency, limits = self._prices.currency, execution.limits
        # A limit of 0 is only ever checked after a call, when the call is
        # paid for. So the ledger is told whether this run can spend at all,
        # and refuses one that can when 0 is all there is.
        free = self._spends_nothing(execution)

        def reserve() -> Reservation:
            return ledger.reserve(
                scope,
                execution_id=execution.id,
                currency=currency,
                max_cost=limits.max_cost,
                timeout_seconds=limits.timeout_seconds,
                spends_nothing=free,
            )

        write = asyncio.ensure_future(asyncio.to_thread(reserve))
        try:
            reservation = await asyncio.shield(write)
        except BudgetExceeded as exc:
            if isinstance(exc, AgentBudgetExceeded):
                execution.refused_agent = exc.agent_id or None
            self._limit(execution, exc.code, exc.message)
            raise _Terminate(_S.BUDGET_EXHAUSTED, exc.code, exc.message) from exc
        except StorageError as exc:
            raise _Terminate(
                _S.FAILED,
                exc.code,
                f"the run was not started because its spending can't be recorded: {exc.message}",
            ) from exc
        except asyncio.CancelledError:
            await asyncio.wait([write])
            if not write.cancelled() and write.exception() is None:
                execution.spending_reserved = True
            raise
        execution.spending_reserved = True
        self._reservations[execution.id] = reservation
        if reservation.cap is not None:
            execution.budget_cap = reservation.cap
            execution.limits = limits.model_copy(update={"max_cost": reservation.cap})
        self._emit(
            execution,
            EventType.BUDGET_RESERVED,
            cap=None if reservation.cap is None else format_money(reservation.cap),
            currency=reservation.currency,
        )

    def _spends_nothing(self, execution: Execution) -> bool:
        """Whether every model that may answer this run is priced at 0.

        A model with no price is not free: unknown is never zero.
        """
        try:
            candidates = candidate_models(self._provider, execution.model)
            prices = [self._prices.price_for(provider, model) for provider, model in candidates]
        except Exception:
            return False
        return bool(prices) and all(price is not None and price.is_free for price in prices)

    def _worst_case(
        self, execution: Execution, request: ModelRequest | None, provider: str, model: str
    ) -> Decimal | None:
        """The most one model call can have cost, or None if that can't be said.

        The output is bounded by the request's ``max_output_tokens``, which
        every adapter sends as the provider's own limit, or by the cap an
        endpoint sends in its place (``output_token_cap``: the larger, where
        a router may have asked either). The input is bounded
        by the size of the request: a token is at least one byte of it, and
        the serialized request is longer than what is sent. Both at the
        highest price among the models that may have answered, and the model
        the call was attributed to. With a router an interrupted call is
        attributed to no route at all, and a name is not proof of a price.
        One model without a price, and nothing is claimed.
        """
        if request is None:
            return None
        try:
            prices = [
                self._prices.price_for(*pair)
                for pair in candidate_models(self._provider, execution.model)
            ]
            attributed = self._prices.price_for(provider, model)
            if attributed is not None:
                prices.append(attributed)
            size = len(request.model_dump_json().encode("utf-8", "surrogatepass"))
            lost = ModelUsage(
                provider=provider,
                model=model,
                input_tokens=size + LOST_CALL_TOKEN_ALLOWANCE,
                output_tokens=output_token_cap(self._provider, request.max_output_tokens),
            )
            if not prices or any(known is None for known in prices):
                return None
            return max(known.cost(lost) for known in prices if known is not None)
        except Exception:
            return None

    def _cost_ceiling(self, execution: Execution) -> Decimal | None:
        """The most this run can have cost, when its cost is unknown and that
        can still be said. None otherwise, and the ledger then charges the
        whole reservation.

        It can be said when every call with unknown usage has a worst case
        (:meth:`_worst_case`) and everything else has a price. Tokens that
        were reported are counted at their price as well, so a call that
        reported part of its usage is counted twice rather than too little.
        """
        if execution.cost.total is not None:
            return None
        try:
            entries = execution.ledger.by_model()
            bounds = self._worst_cases.get(execution.id, [])
            if len(bounds) != sum(entry.unmetered_calls for entry in entries):
                return None  # a call went unrecorded somewhere: no claim is made
            ceiling = Decimal(0)
            for bound in bounds:
                if bound is None:
                    return None
                ceiling += bound
            for entry in entries:
                price = self._prices.price_for(entry.provider, entry.model)
                if price is not None:
                    ceiling += price.cost(entry)
                elif entry.calls or entry.input_tokens or entry.output_tokens:
                    return None  # something answered that has no price
            return ceiling
        except Exception:
            return None

    async def _settle_spending(self, execution: Execution) -> None:
        """Report what this run used to the ledger that admitted it.

        If this fails, the reservation stays in the ledger and keeps counting
        in full, which is the cautious direction, and an event says so.
        """
        if self._spending is None or not execution.spending_reserved:
            return
        ledger = self._spending
        try:
            scope = Scope(user_id=execution.user_id, workspace_id=execution.workspace_id)
            costs = {(entry.provider, entry.model): entry.cost for entry in execution.cost.by_model}
            usage = RunUsage(
                state=execution.state.value,
                currency=execution.cost.currency,
                cost=execution.cost.total,
                known_cost=execution.cost.known_subtotal,
                cost_ceiling=self._cost_ceiling(execution),
                lines=tuple(
                    UsageLine(
                        provider=entry.provider,
                        model=entry.model,
                        calls=entry.calls,
                        input_tokens=entry.input_tokens,
                        output_tokens=entry.output_tokens,
                        unmetered_calls=entry.unmetered_calls,
                        cost=costs.get((entry.provider, entry.model)),
                        route=entry.route,
                    )
                    for entry in execution.ledger.by_model()
                ),
            )
        except Exception as exc:
            self._emit(execution, EventType.BUDGET_FAILED, error=type(exc).__name__)
            return
        write: asyncio.Future[RunRecord] = asyncio.ensure_future(
            asyncio.to_thread(ledger.settle, scope, execution.id, usage)
        )
        try:
            record = await asyncio.shield(write)
        except asyncio.CancelledError:
            await asyncio.wait([write])
            raise
        except Exception as exc:
            message = exc.message if isinstance(exc, StorageError) else type(exc).__name__
            self._emit(execution, EventType.BUDGET_FAILED, error=message)
            return
        self._emit(
            execution,
            EventType.BUDGET_SETTLED,
            charged=format_money(record.charged),
            currency=record.currency,
            cost_known=record.cost is not None,
        )

    # ================================================================ sessions
    def _session_scope(self, execution: Execution) -> Scope:
        try:
            return Scope(user_id=execution.user_id, workspace_id=execution.workspace_id)
        except ValueError as exc:
            raise _Terminate(
                _S.FAILED,
                StorageError.code,
                "the user or workspace ID can't be used as a storage scope",
            ) from exc

    async def _load_session(self, execution: Execution, seen: str | None = None) -> None:
        """Put the session's stored messages in front of this run's objective.

        What comes back is untrusted data that the store has validated into
        messages. It becomes history the model reads. It changes nothing
        about which tools exist, what policy allows or what the limits are.
        """
        if self._sessions is None:
            return
        scope = self._session_scope(execution)
        if fullmatch(IDENTIFIER_PATTERN, execution.session_id) is None:
            # The store would refuse this ID when the turn is saved, which is
            # after the model has been called and paid for. Refuse it now.
            raise _Terminate(
                _S.FAILED,
                StorageError.code,
                "a session ID must be 1 to 64 letters, digits, dots, dashes or underscores, "
                "and start with a letter or a digit",
            )
        try:
            # In a worker thread: a read waits for a writer in another
            # process, and the event loop must stay free to enforce the
            # run's timeout. Abandoning a read on timeout is harmless.
            loaded = await asyncio.to_thread(
                self._sessions.load_session, scope, execution.session_id
            )
        except StorageError as exc:
            # Running without the history would answer a different
            # conversation from the one the caller asked to continue.
            raise _Terminate(_S.FAILED, exc.code, exc.message) from exc
        if seen is not None and loaded.revision != seen:
            raise _Terminate(
                _S.FAILED,
                SessionConflict.code,
                "the session has changed since it was last seen here; nothing was asked",
            )
        stored = loaded.messages
        execution.messages[0:0] = [item.message for item in stored]
        execution.history_length = len(stored)
        execution.history_revision = loaded.revision
        self._emit(
            execution,
            EventType.SESSION_LOADED,
            session_id=execution.session_id,
            messages=len(stored),
        )

    async def _save_session(self, execution: Execution) -> None:
        """Append this run's messages to its session, all or none.

        The write runs in a worker thread, and a thread can't be stopped. If
        the run is cancelled or times out while the write is in flight, this
        waits for the write to end before passing the cancellation on, and
        records what it did: the run then ends as cancelled or timed out
        *with* ``session_saved`` true, because that is what happened.
        """
        if self._sessions is None:
            return
        store = self._sessions
        scope = self._session_scope(execution)
        new = list(execution.new_messages)

        def append() -> SessionRecord:
            return store.append_messages(
                scope,
                execution.session_id,
                execution_id=execution.id,
                messages=new,
                expected_count=execution.history_length,
                expected_revision=execution.history_revision,
                title=execution.objective,
            )

        write = asyncio.ensure_future(asyncio.to_thread(append))
        try:
            record = await asyncio.shield(write)
        except StorageError as exc:
            raise _Terminate(
                _S.FAILED, exc.code, f"the answer was produced but not saved: {exc.message}"
            ) from exc
        except asyncio.CancelledError:
            await asyncio.wait([write])
            if not write.cancelled() and write.exception() is None:
                self._session_saved(execution, len(new), write.result())
            raise
        self._session_saved(execution, len(new), record)

    def _session_saved(self, execution: Execution, count: int, record: SessionRecord) -> None:
        execution.session_saved = True
        self._emit(
            execution,
            EventType.SESSION_SAVED,
            session_id=execution.session_id,
            messages=count,
            total_messages=record.message_count,
        )

    # ================================================================ knowledge
    async def _retrieve_knowledge(self, execution: Execution) -> None:
        """Look up stored project knowledge for the objective, once per run.

        The lookup runs in a worker thread: it reads a file and, with the
        semantic layer on, makes one bounded HTTP call, and neither may stall
        the event loop that enforces the run's timeout.

        What comes back is untrusted text. It is handed to the context
        builder and to nothing else.
        """
        if self._knowledge is None:
            return
        scope = self._session_scope(execution)
        try:
            result = await asyncio.to_thread(self._knowledge.retrieve, scope, execution.objective)
        except StorageError as exc:
            # The caller asked for a run that uses its stored knowledge.
            # Answering without it, silently, would be a different run.
            raise _Terminate(_S.FAILED, exc.code, exc.message) from exc
        if result.degraded is not None:
            self._emit(execution, EventType.KNOWLEDGE_DEGRADED, reason=result.degraded)
        hits = result.hits
        if (clean := self._clean_context) is not None:
            # Clean before fitting, which can cut through a credential.
            hits = tuple(
                hit.model_copy(
                    update={
                        "title": clean(hit.title),
                        "text": clean(hit.text),
                        "source": clean(hit.source),
                    }
                )
                for hit in hits
            )
        execution.knowledge = self._context.fit_knowledge(execution.messages, hits)
        # IDs, ranks and scores: enough to audit what the model was shown
        # and why. Never the text, which `vanthor knowledge show` can print.
        self._emit(
            execution,
            EventType.KNOWLEDGE_RETRIEVED,
            mode=result.mode,
            injected=len(execution.knowledge),
            chunks=[
                {
                    "document_id": hit.document_id,
                    "chunk": hit.position,
                    "score": round(hit.score, 6),
                    "lexical_rank": hit.lexical_rank,
                    "semantic_rank": hit.semantic_rank,
                }
                for hit in result.hits
            ],
        )

    def _report_trimming(self, execution: Execution, request: ModelRequest) -> None:
        """Say so when the context budget left part of the history out."""
        # The reference message is in the request and not in the conversation.
        sent = (
            len(request.messages)
            - (1 if execution.knowledge else 0)
            - (1 if execution.delegated else 0)
            - self._context.extra_messages
        )
        dropped = len(execution.messages) - sent
        if dropped > 0 and dropped != execution.context_dropped:
            self._emit(
                execution,
                EventType.CONTEXT_TRIMMED,
                dropped=dropped,
                sent=sent,
            )
        execution.context_dropped = max(dropped, 0)

    # ================================================================ model
    async def _invoke_model(self, execution: Execution, cancel: CancellationToken) -> ModelResponse:
        messages = execution.messages
        if self._clean_context is not None:
            # A model can echo a credential into a tool call. Keep the original
            # for the caller and send only a clean copy on subsequent calls.
            messages = [clean_message(m, self._clean_context) for m in messages]
        request = self._context.build(
            model=execution.model,
            messages=messages,
            knowledge=execution.knowledge,
            delegated=execution.delegated,
            tools=[
                tool.spec()
                for name in sorted(execution.available_tools)
                if (tool := self._registry.get(name)) is not None
            ],
        )
        self._report_trimming(execution, request)
        attempts = execution.limits.max_provider_retries + 1
        provider = self._provider
        streaming = self._stream and isinstance(provider, StreamingModelProvider)
        for attempt in range(1, attempts + 1):
            if attempt > 1:
                # A retry starts a new model call (with a router, to another
                # model), so it is asked about like the first one, which the
                # loop checked just before it got here.
                self._check_cancel(execution, cancel, stop=True)
            # The attempt number travels with the request so a routing
            # provider can turn "the runtime is retrying" into "use the
            # next route" without keeping a retry budget of its own.
            attempt_request = request.model_copy(update={"attempt": attempt})
            # Every attempt is a call that can be billed, so every attempt
            # is asked about, with the request as it will be sent.
            self._check_room(execution, attempt_request)
            if attempt == 1:
                execution.iterations += 1
            self._emit(
                execution,
                EventType.MODEL_INVOKED,
                provider=self._provider.name,
                model=execution.model,
                iteration=execution.iterations,
                attempt=attempt,
                stream=streaming,
            )
            accumulator = StreamAccumulator(attempt_request.model) if streaming else None
            try:
                try:
                    if accumulator is not None and isinstance(provider, StreamingModelProvider):
                        response = await self._consume_stream(
                            execution, provider, attempt_request, cancel, accumulator
                        )
                    else:
                        response = await provider.complete(attempt_request)
                except BaseException as exc:
                    # Whatever happens to this attempt next (retry, failure,
                    # cancellation), what it may have cost is settled first.
                    self._record_lost_call(execution, exc, accumulator, attempt_request)
                    raise
            except _Terminate:
                raise  # cancelled between two stream events
            except ProviderError as exc:
                if exc.retryable and attempt < attempts:
                    self._refuse_blind_retry(execution, exc)
                    self._emit(execution, EventType.MODEL_RETRY, error=exc.message, attempt=attempt)
                    continue
                raise _Terminate(_S.FAILED, exc.code, exc.message) from exc
            except InvalidModelResponse as exc:
                # The call succeeded but the adapter could not map the answer.
                # Asking again would spend the retry budget on the same garbage,
                # so this fails the run under its own code (ADR-0011).
                raise _Terminate(_S.FAILED, exc.code, exc.message) from exc
            except Exception as exc:
                # An adapter bug or an SDK error it failed to map. Fail the run
                # instead of escaping run() and leaving the record non-terminal.
                raise _Terminate(
                    _S.FAILED,
                    ProviderError.code,
                    f"provider raised an unexpected {type(exc).__name__}",
                ) from exc
            if not isinstance(response, ModelResponse):
                # Something answered, and what it used was never reported.
                self._account(
                    execution,
                    provider=self._provider.name,
                    model=execution.model,
                    usage=Usage(),
                    complete=False,
                    request=attempt_request,
                )
                raise _Terminate(
                    _S.FAILED, InvalidModelResponse.code, "provider returned a non-ModelResponse"
                )
            # Account for the response before judging it: the tokens were
            # spent even if the answer turns out to be unusable.
            entry = self._account(
                execution,
                provider=response.provider or self._provider.name,
                model=response.model,
                usage=response.usage,
                request=attempt_request,
                route=response.route,
            )
            self._emit(
                execution,
                EventType.MODEL_RESPONDED,
                # The ledger's names, not the response's: those are untrusted
                # text and the ledger has made them safe to print.
                provider=entry.provider,
                model=entry.model,
                stop_reason=response.stop_reason.value,
                tool_calls=len(response.message.tool_calls),
                input_tokens=response.usage.input_tokens,
                output_tokens=response.usage.output_tokens,
            )
            if response.stop_reason is StopReason.TOOL_USE and not response.message.tool_calls:
                raise _Terminate(
                    _S.FAILED,
                    InvalidModelResponse.code,
                    "stop reason was tool_use but no tool calls were present",
                )
            return response
        raise AssertionError("unreachable")  # pragma: no cover

    def _refuse_blind_retry(self, execution: Execution, error: ProviderError) -> None:
        """End the run instead of retrying, when a spending limit applies and
        the failed call may already have cost something nobody can state.

        A call that failed after it was sent (a timeout while waiting, a cut
        connection, a chain's silent route) is recorded as unmetered: the
        host may have generated, and billed, an answer nobody received. With
        a limit on the run (its own ``max_cost``, or what a budget's
        reservation left it) the cost is then unknown, and the limit can no
        longer be evaluated. Retrying first and checking afterwards would
        send a second billed call under a limit that had already stopped
        counting. So the check comes before the retry (ADR-0024, decision
        47). Without a limit, and for a failure that can't have cost
        anything (a refused connection, an error status, a model priced at
        0), the retry goes ahead as before.
        """
        if execution.limits.max_cost is None or execution.cost.total is not None:
            # No limit to protect, or the cost is still known. A known cost
            # over the limit is the loop's own check, after the call.
            return
        unknown = ", ".join(
            f"{entry.provider}/{entry.model} ({entry.unknown_reason})"
            for entry in execution.cost.unknown
        )
        self._limit(execution, "max_cost", f"cost unknown: {unknown}")
        raise _Terminate(
            _S.BUDGET_EXHAUSTED,
            "cost_unknown",
            "max_cost is set, and a model call failed after it may have been billed, so it "
            f"was not retried ({error.message}): the cost of this run "
            f"can't be computed: {unknown}",
        ) from error

    async def _consume_stream(
        self,
        execution: Execution,
        provider: StreamingModelProvider,
        request: ModelRequest,
        cancel: CancellationToken,
        accumulator: StreamAccumulator,
    ) -> ModelResponse:
        """Drain one streamed response into a ``ModelResponse`` (ADR-0013).

        Text is published as ``model.delta`` events while it arrives. Nothing
        else happens until the stream has ended properly: tool calls only
        exist once the accumulator has built the full response, and the caller
        then validates it exactly like a ``complete()`` result.

        The caller owns ``accumulator``, so when the stream fails it can see
        how far it got and account for it.
        """
        events = None
        try:
            events = provider.stream(request)
            async for event in events:
                accumulator.add(event)
                if isinstance(event, TextDelta) and event.text:
                    self._emit(
                        execution,
                        EventType.MODEL_DELTA,
                        text=event.text,
                        iteration=execution.iterations,
                    )
                # Each await on the stream is also where the wall-clock limit
                # can fire, so both limits apply between any two events.
                self._check_cancel(execution, cancel)
            return accumulator.result()
        except ProviderError as exc:
            if exc.retryable and accumulator.has_output:
                # Part of an answer has already been published. A second
                # attempt would start a new, possibly different answer (with a
                # router, from a different model) behind text nobody can take
                # back, so a stream is only retried while it is still silent.
                raise ProviderError(
                    f"the response stream was interrupted after output had started: {exc.message}",
                    retryable=False,
                    unmetered=exc.unmetered,
                    provider=exc.provider,
                    model=exc.model,
                    route=exc.route,
                ) from exc
            raise
        finally:
            # Closing the stream is what lets a provider release its
            # connection when the stream is abandoned half way.
            close = getattr(events, "aclose", None)
            if close is not None:
                with contextlib.suppress(Exception):
                    await close()

    # ================================================================ accounting
    def _account(
        self,
        execution: Execution,
        *,
        provider: str,
        model: str,
        usage: Usage,
        complete: bool = True,
        request: ModelRequest | None = None,
        route: str | None = None,
    ) -> ModelUsage:
        """Record one call in the ledger and re-price the execution.

        The only place the runtime does accounting. If it fails, the run ends
        as ``FAILED`` with the code ``accounting_error``: carrying on would
        mean budgets and a cost report built on numbers known to be wrong.

        ``request`` is what the call was asked with. When the call's usage
        turns out to be unknown, its worst case is worked out from it.
        """
        try:
            unmetered = sum(entry.unmetered_calls for entry in execution.ledger.by_model())
            entry = execution.ledger.record(
                provider=provider,
                model=model,
                usage=usage,
                complete=complete,
                route=self._own_route(route),
            )
            if sum(each.unmetered_calls for each in execution.ledger.by_model()) > unmetered:
                self._worst_cases.setdefault(execution.id, []).append(
                    self._worst_case(execution, request, entry.provider, entry.model)
                )
            execution.cost = self._prices.cost_of(execution.ledger.by_model())
        except Exception as exc:
            # Whatever the last good report said, it no longer covers the run.
            execution.cost = CostReport(
                currency=self._prices.currency, total=None, known_subtotal=Decimal(0)
            )
            raise _Terminate(
                _S.FAILED,
                AccountingError.code,
                f"usage and cost accounting failed ({type(exc).__name__})",
            ) from exc
        return entry

    def _own_route(self, route: str | None) -> str | None:
        """``route`` if it is a label this run's own chain can have written.

        A label is kept only when the provider this runtime calls is a named
        chain and the label is that chain's (``chat/...`` from ``route_chat``).
        Anything else is dropped: a provider called directly, the unnamed
        router and a chain of another name label nothing, whatever a response
        or a stream's first event says (ADR-0024, decision 26). The chain
        already overwrites what its routes return. This is the second lock,
        in the one place where a label reaches the ledger.
        """
        provider = self._provider
        if not route or not isinstance(provider, RoutingProvider) or provider.chain is None:
            return None
        return route if route.startswith(f"{provider.chain}/") else None

    def _record_lost_call(
        self,
        execution: Execution,
        error: BaseException,
        accumulator: StreamAccumulator | None,
        request: ModelRequest | None = None,
    ) -> None:
        """Account for a model call that ended in ``error`` instead of a response.

        "Unknown is never zero" (ADR-0012): if the provider may have done work
        for this call, the call is recorded as unmetered, so a priced model's
        cost becomes unknown rather than silently too low. It is recorded when

        * a stream had started (with whatever counts it had reported);
        * the provider says the request went out and the answer was lost
          (``ProviderError.unmetered``);
        * an answer arrived but was unusable, the provider failed in a way
          nobody classified, or the run was stopped while the call was in
          flight.

        It is not recorded when the provider says nothing can have happened: a
        refused connection, an error status, a configuration problem.
        """
        name, model, usage = self._provider.name, execution.model, Usage()
        route: str | None = None
        provider = self._provider
        if request is not None and isinstance(provider, RoutingProvider) and provider.chain:
            # A chain's call that ended without saying who had been asked: an
            # answer that could not be mapped, or a run stopped before the
            # first event of a stream. Selection keeps no state, so the chain
            # can still say which route this attempt went to, and the call is
            # filed under that route and its model instead of under
            # "route_chat/auto" with no label, which would read as a call no
            # chain made (ADR-0024, decision 28). Only a named chain is
            # asked: the unnamed router files a lost call as it always did.
            try:
                asked = provider.asked(request)
            except Exception:
                # This runs while another failure is being accounted for:
                # that failure is the one to report, and the call is then
                # filed as before, under the chain's own name.
                asked = None
            if asked is not None:
                name, model, route = asked
        if accumulator is not None and accumulator.started:
            name, model, usage = accumulator.provider or name, accumulator.model, accumulator.usage
            route = accumulator.route or route
        elif isinstance(error, ProviderError):
            if not error.unmetered:
                return
            name, model = error.provider or name, error.model or model
            route = error.route or route
        try:
            self._account(
                execution,
                provider=name,
                model=model,
                usage=usage,
                complete=False,
                request=request,
                route=route,
            )
        except _Terminate:
            if isinstance(error, Exception):
                raise
            # A cancellation has to stay a cancellation. _account has already
            # marked the cost as unknown, so nothing is being hidden.

    # ================================================================ tools
    async def _handle_tool_call(
        self, execution: Execution, call: ToolCall, cancel: CancellationToken
    ) -> ToolResult:
        # A stop that was asked for while an earlier call of this response
        # ran applies before the next one starts.
        self._check_cancel(execution, cancel, stop=True)
        self._emit(
            execution,
            EventType.TOOL_REQUESTED,
            tool_call_id=call.id,
            tool=call.name,
            arguments=call.arguments,
        )

        # Duplicate execution protection: a tool call ID runs at most once.
        if call.id in execution.seen_tool_call_ids:
            return self._reject(execution, call, "duplicate_tool_call", "tool call ID already used")
        execution.seen_tool_call_ids.add(call.id)

        if execution.tool_calls >= execution.limits.max_tool_calls:
            self._limit(execution, "max_tool_calls", str(execution.limits.max_tool_calls))
            raise _Terminate(
                _S.BUDGET_EXHAUSTED,
                "max_tool_calls",
                f"reached the maximum of {execution.limits.max_tool_calls} tool calls",
            )
        execution.tool_calls += 1

        # 1. Name and schema validation.
        validation = self._registry.validate(call.name, call.arguments, execution.available_tools)
        tool, arguments = validation.tool, validation.arguments
        if not validation.ok or tool is None or arguments is None:
            if validation.error_code == "unknown_tool":
                # A model reaching for a tool it was never shown is worth a
                # record: it is what an injected instruction looks like, and
                # what a plugin's tool looks like from another workspace.
                # The name is the model's text and the log is forever, so
                # it is stored only if it has the shape of a tool name.
                await self._record(
                    execution,
                    TOOL_REJECTED,
                    code="unknown_tool",
                    tool=_recordable(call.name, TOOL_NAME_PATTERN),
                    tool_call_id=_recordable(call.id, _RECORDABLE_CALL_ID),
                )
            return self._reject(
                execution,
                call,
                validation.error_code or "invalid_tool_call",
                validation.error or "tool call could not be validated",
            )
        self._emit(execution, EventType.TOOL_VALIDATED, tool_call_id=call.id, tool=tool.name)

        # 2. Permission policy (default deny). A policy that crashes denies.
        try:
            decision = self._policy.evaluate(
                PolicyRequest(
                    tool=tool,
                    arguments=arguments,
                    user_id=execution.user_id,
                    workspace_id=execution.workspace_id,
                    agent_id=execution.agent_id,
                )
            )
        except Exception:
            decision = PolicyDecision(Decision.DENY, "policy evaluation failed")
        # A tool that declares requires_approval always gets a human, whatever
        # the policy said. The runtime enforces this, so a custom policy can't
        # forget it.
        if decision.decision is Decision.ALLOW and tool.requires_approval:
            decision = PolicyDecision(
                Decision.REQUIRE_APPROVAL,
                f"tool {tool.name!r} requires approval",
                decision.capabilities,
            )
        # An earlier call of this tool ended without an answer, so what it
        # changed is not known (ADR-0031). Whether to run it again is then
        # not the model's to decide, whatever the policy allows: it becomes
        # a question for a person, with that fact in it.
        earlier = (
            self._unknown.get(execution.id, {}).get(tool.name)
            if tool.changes_something and not tool.repeat_safe
            else None
        )
        if earlier is not None and decision.decision is not Decision.DENY:
            decision = PolicyDecision(
                Decision.REQUIRE_APPROVAL,
                f"{earlier}. Running {tool.name!r} again may do the same thing twice",
                decision.capabilities,
            )
        subject, described = _audit_subject(
            self._audit_key, call, tool, arguments.model_dump(mode="json")
        )
        if earlier is not None:
            # In the record of the decision: what kind of question it was.
            subject = {**subject, "after_unknown_outcome": True}
        # Which secrets this call would be handed, by name. Decided from the
        # policy's decision, and written into the record of that decision.
        secret_names = self._secret_names(execution, tool, decision)
        granted = {**subject, "secrets": list(secret_names)} if secret_names else subject
        if decision.decision is Decision.DENY:
            self._emit(
                execution,
                EventType.POLICY_DENIED,
                tool_call_id=call.id,
                tool=tool.name,
                reason=decision.reason,
            )
            # Denied whether or not the record could be written.
            await self._record(execution, POLICY_DENIED, reason=decision.reason, **subject)
            return _error_result(call, "permission_denied", decision.reason)
        if not described and self._audit is not None:
            # The arguments have no digest (a NaN has no canonical JSON), so
            # the record a person would later check against would be missing
            # its subject. Not recorded in full means not run.
            self._emit(
                execution,
                EventType.AUDIT_FAILED,
                record=POLICY_ALLOWED,
                error="the arguments can't be given a digest",
            )
            return self._unrecorded(execution, call)

        # 3. Human approval, when required.
        if decision.decision is Decision.REQUIRE_APPROVAL:
            self._transition(execution, _S.AWAITING_APPROVAL)
            self._emit(
                execution,
                EventType.APPROVAL_REQUESTED,
                tool_call_id=call.id,
                tool=tool.name,
                reason=decision.reason,
            )
            try:
                answer = await self._approver.request(
                    ApprovalRequest(
                        execution_id=execution.id,
                        tool_call_id=call.id,
                        tool_name=tool.name,
                        arguments=arguments.model_dump(mode="json"),
                        reason=decision.reason,
                        plugin=tool.plugin,
                        risk=tool.risk.value,
                        unknown_outcome=earlier or "",
                    )
                )
            except Exception:
                answer = False  # a broken approval channel declines
            # Only an explicit True approves, bare or inside a response.
            if isinstance(answer, ApprovalResponse):
                approved, method = answer.approved is True, str(answer.method)[:40]
            else:
                approved, method = answer is True, "unspecified"
            if earlier is not None and method != INTERACTIVE:
                # A yes that no person typed for this request (an approval
                # stored before the run, an approver that does not know the
                # question) is not an answer to it. Enforced here, so an
                # approver can't forget it.
                approved = False
            self._emit(
                execution,
                EventType.APPROVAL_RESOLVED,
                tool_call_id=call.id,
                approved=approved,
                method=method,
            )
            self._transition(execution, _S.AWAITING_TOOL)
            recorded = await self._record(
                execution,
                APPROVAL_GRANTED if approved else APPROVAL_DECLINED,
                method=method,
                **(granted if approved else subject),
            )
            if not approved and earlier is not None:
                who = (
                    "a person declined to run it again"
                    if method == INTERACTIVE
                    else "no person could be asked whether to run it again"
                )
                return _error_result(
                    call,
                    EFFECT_UNKNOWN,
                    f"{tool.name} was not run: {earlier}, and {who}. If a tool that only "
                    "reads can show what happened, use it. Otherwise say in your answer "
                    "what could not be confirmed",
                )
            if not approved:
                return _error_result(call, "approval_declined", "a human declined this tool call")
            if not recorded:
                return self._unrecorded(execution, call)
            if earlier is not None:
                # A person has looked and said yes. The question is not
                # asked again for this tool unless a call of it ends
                # without an answer again.
                self._unknown.get(execution.id, {}).pop(tool.name, None)
        else:
            if not await self._record(
                execution,
                POLICY_ALLOWED,
                capabilities=sorted(decision.capabilities),
                **granted,
            ):
                return self._unrecorded(execution, call)
            self._emit(execution, EventType.POLICY_ALLOWED, tool_call_id=call.id, tool=tool.name)

        # 4. Execute. The last look at the stop check is here, after the
        # wait for a person that step 3 may have been.
        self._check_cancel(execution, cancel, stop=True)
        # A tool that changes something: written down before its handler
        # starts (ADR-0031). Not recorded means not run, as with the audit
        # log. If this run ends inside the call (a stop, Ctrl-C, the
        # process), the row is never closed, and that is what it says.
        effect: int | None = None
        if tool.changes_something and self._effects is not None:
            try:
                effect = await asyncio.to_thread(
                    self._effects.begin,
                    EffectStart(
                        execution_id=execution.id,
                        tool_call_id=_recordable(call.id, _RECORDABLE_CALL_ID),
                        tool=tool.name,
                        plugin=tool.plugin or "",
                        repeat_safe=tool.repeat_safe,
                    ),
                )
            except Exception as exc:
                message = exc.message if isinstance(exc, StorageError) else type(exc).__name__
                self._emit(execution, EventType.AUDIT_FAILED, record=EFFECT_RECORD, error=message)
                return self._reject(
                    execution,
                    call,
                    EFFECT_UNRECORDED,
                    "the start of this call could not be written down, so the tool was not run",
                )
        # On the run's record before it starts, as not answered. If the run
        # ends inside the call, that stays, and is true.
        started = ToolRun(call_id=call.id, tool=tool.name, changes_something=tool.changes_something)
        execution.tool_runs.append(started)
        outcome = await self._until_stopped(
            execution,
            cancel,
            self._registry.execute(
                tool,
                arguments,
                ToolContext(
                    execution_id=execution.id,
                    tool_call_id=call.id,
                    user_id=execution.user_id,
                    workspace_id=execution.workspace_id,
                    capabilities=decision.capabilities,
                    secrets=self._hand_secrets(execution, call, tool, decision, secret_names),
                ),
            ),
        )
        # A timeout or a crash is not an answer: the handler may have done
        # its work, or part of it. Any other failure is the tool saying what
        # it did or refused.
        answered = outcome.ok or outcome.error_code not in NO_ANSWER_CODES
        execution.tool_runs[-1] = replace(
            started, answered=answered, ok=outcome.ok, code=outcome.error_code or ""
        )
        if tool.changes_something:
            if not answered and not tool.repeat_safe:
                self._unknown.setdefault(execution.id, {})[tool.name] = (
                    f"an earlier call of {tool.name} in this run ended without an answer "
                    f"({outcome.error_code}), so what it changed is not known"
                )
            if effect is not None and self._effects is not None:
                try:
                    await asyncio.to_thread(
                        self._effects.end,
                        effect,
                        answered=answered,
                        code="" if answered else (outcome.error_code or ""),
                    )
                except Exception as exc:
                    # The row stays open, which reads as unknown: the
                    # cautious direction. Said, because it will be asked.
                    message = exc.message if isinstance(exc, StorageError) else type(exc).__name__
                    self._emit(
                        execution, EventType.AUDIT_FAILED, record=EFFECT_RECORD, error=message
                    )
        # Before the result goes anywhere at all: no secret this run handed
        # to a tool leaves in a tool's result. The whole result is searched,
        # and only then cut to size: a result that was cut first could end
        # in the first half of a secret, which nothing would recognise.
        whole = outcome.content if outcome.complete is None else outcome.complete
        content = self._registry.bound(redact(whole, self._handed.get(execution.id, ())))
        if outcome.ok:
            self._emit(
                execution,
                EventType.TOOL_COMPLETED,
                tool_call_id=call.id,
                tool=tool.name,
                content=content,
            )
        else:
            self._emit(
                execution,
                EventType.TOOL_FAILED,
                tool_call_id=call.id,
                tool=tool.name,
                code=outcome.error_code,
                content=content,
            )
        return ToolResult(
            tool_call_id=call.id,
            tool_name=tool.name,
            content=content,
            is_error=not outcome.ok,
        )

    async def _until_stopped(
        self,
        execution: Execution,
        cancel: CancellationToken,
        running: Coroutine[object, object, ExecutionOutcome],
    ) -> ExecutionOutcome:
        """Wait for a tool, and keep asking the stop check while waiting.

        Without this a stop file would only be seen when the tool returns,
        which for a tool that hangs is its whole timeout. When the stop
        check says stop, the tool's task is cancelled and waited for. A
        plugin tool's handler ends its host process when it is cancelled
        (ADR-0019), so the tool is really over when the run says it is. A
        synchronous in-process tool can only be abandoned, as with Ctrl-C.
        """
        if self._stop_check is None:
            return await running
        task = asyncio.ensure_future(running)
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=STOP_POLL_SECONDS)
                if done:
                    return task.result()
                self._check_cancel(execution, cancel, stop=True)
        finally:
            if not task.done():
                task.cancel()
                # wait() returns when the task has ended and raises nothing
                # of the task's own. A cancellation of this run that arrives
                # meanwhile still comes through, as it must.
                await asyncio.wait({task})

    # ================================================================ secrets
    def _secret_names(
        self, execution: Execution, tool: Tool, decision: PolicyDecision
    ) -> tuple[str, ...]:
        if self._secrets is None or decision.decision is Decision.DENY:
            return ()
        try:
            return tuple(
                self._secrets.names_for(
                    tool,
                    capabilities=decision.capabilities,
                    user_id=execution.user_id,
                    workspace_id=execution.workspace_id,
                )
            )
        except Exception:
            return ()  # a broken broker hands out nothing

    def _hand_secrets(
        self,
        execution: Execution,
        call: ToolCall,
        tool: Tool,
        decision: PolicyDecision,
        names: tuple[str, ...],
    ) -> Mapping[str, SecretValue]:
        """The secrets for this one call, resolved now, and remembered for
        redaction. The event names them. It never holds a value."""
        if self._secrets is None or not names:
            return NO_SECRETS
        try:
            handed = self._secrets.resolve(
                tool,
                capabilities=decision.capabilities,
                user_id=execution.user_id,
                workspace_id=execution.workspace_id,
            )
            # Only what the record of this decision named.
            handed = {name: value for name, value in handed.items() if name in names}
            values = {name: value.reveal() for name, value in handed.items()}
            # A value too short to be removed from a result without shredding
            # it is not handed out, whatever the broker did. The broker says
            # which names it held back for the same reason.
            short = {name for name, value in values.items() if len(value) < MIN_SECRET_CHARS}
            handed = {name: value for name, value in handed.items() if name not in short}
            short |= set(names) & set(
                self._secrets.too_short(
                    tool,
                    capabilities=decision.capabilities,
                    user_id=execution.user_id,
                    workspace_id=execution.workspace_id,
                )
            )
        except Exception:
            handed, values, short = {}, {}, set()
        short -= set(handed)
        self._handed.setdefault(execution.id, set()).update(
            value for name, value in values.items() if name in handed
        )
        self._emit(
            execution,
            EventType.SECRETS_PROVIDED,
            tool_call_id=call.id,
            tool=tool.name,
            names=sorted(handed),
            missing=sorted(set(names) - set(handed) - short),
            too_short=sorted(short),
        )
        return MappingProxyType(dict(handed)) if handed else NO_SECRETS

    def _reject(self, execution: Execution, call: ToolCall, code: str, error: str) -> ToolResult:
        self._emit(
            execution,
            EventType.TOOL_REJECTED,
            tool_call_id=call.id,
            tool=call.name,
            code=code,
            error=error,
        )
        return _error_result(call, code, error)

    # ================================================================ limits & state
    def _check_tokens(self, execution: Execution) -> None:
        cap = execution.limits.max_total_tokens
        if cap is not None and execution.usage.total_tokens > cap:
            self._limit(execution, "max_total_tokens", f"{execution.usage.total_tokens} > {cap}")
            raise _Terminate(
                _S.BUDGET_EXHAUSTED, "max_total_tokens", f"token budget of {cap} exceeded"
            )

    def _check_room(self, execution: Execution, request: ModelRequest) -> None:
        """Before a model call: end the run if the call could take it past
        its cost limit. The call is then not made.

        The limit is ``max_cost``: the run's own, or what the spending
        ledger's reservation left it. What the call can cost at most is
        :meth:`_worst_case`, the bound a lost call is charged with: every
        byte of the request as an input token, the whole output limit as
        used, at the highest price among the models that may answer. It is
        high on purpose. A run stops with money left that a real call would
        not have used, and never after a call it could not pay for. With no
        bound (a model that has no price), nothing can be compared, and the
        call is not made either: before this check it was made once and the
        run stopped when its cost could not be computed.

        A run that is refused its **first** call did nothing. If what held
        it is a remainder that grows back (what a day's budget or an
        agent's budget had left, or what another run of the same assignment
        holds, as the reservation says), the run ends as the ledger's own
        refusal would have ended it, with that code: a queue hands such a
        task back instead of counting an attempt. A limit that is the same
        for every run, and any refusal after work was done, is
        ``max_cost``: an attempt. One remainder does not grow back, what is
        left of an engineering assignment's cost limit: a run it stops,
        before its first call or a later one, ends with the code that fails
        the assignment (``forge_cost_limit``).
        """
        cap = execution.limits.max_cost
        if cap is None:
            return
        spent = self._known_cost(execution)
        currency = execution.cost.currency
        bound = self._worst_case(execution, request, self._provider.name, execution.model)
        if bound is None:
            unpriced = self._unpriced(execution)
            self._limit(execution, "max_cost", f"cost unknown: no price for {unpriced}")
            raise _Terminate(
                _S.BUDGET_EXHAUSTED,
                "cost_unknown",
                "max_cost is set, and what the next model call can cost has no upper bound "
                f"(no price for {unpriced}), so the call was not made",
            )
        if spent + bound <= cap:
            return
        reservation = self._reservations.get(execution.id)
        source = "" if reservation is None else reservation.lowered_by
        whose = {
            "": "",
            "workspace": " (what the workspace's budget had left for this run)",
            "agent": (
                f" (what the budget of agent {reservation.agent_id} had left for this run)"
                if reservation is not None
                else ""
            ),
            "assignment": " (what the cost limit of the assignment had left for this run)",
            "assignment_held": (
                " (what the cost limit of the assignment had left for this run, while another "
                "of its runs holds a part of it)"
            ),
        }[source]
        message = (
            f"the next model call was not made: it can cost up to {format_money(bound)} "
            f"{currency}, {format_money(spent)} {currency} is spent, and the cost limit of "
            f"{format_money(cap)} {currency}{whose} leaves "
            f"{format_money(max(cap - spent, Decimal(0)))} {currency}"
        )
        code = "max_cost"
        if source == "assignment":
            # What is left of an assignment's limit does not grow back, and
            # no run of the assignment can go on with less than a call can
            # cost. Before any call or after some, this is the ledger's
            # "the limit is reached", which fails the assignment.
            code = AssignmentBudgetExceeded.code
        elif execution.iterations == 0 and reservation is not None and source:
            # Nothing was asked of any model, and what is in the way passes
            # by itself: the run was, in effect, not admitted.
            code = {
                "workspace": BudgetExceeded.code,
                "agent": AgentBudgetExceeded.code,
                "assignment_held": AssignmentBudgetHeld.code,
            }[source]
            if source == "agent":
                execution.refused_agent = reservation.agent_id or None
        self._limit(
            execution,
            code,
            f"{format_money(spent)} + {format_money(bound)} > {format_money(cap)} {currency}",
        )
        raise _Terminate(_S.BUDGET_EXHAUSTED, code, message)

    def _unpriced(self, execution: Execution) -> str:
        """The models that may answer this run and have no price, as text."""
        try:
            names = [
                f"{provider}/{model}"
                for provider, model in candidate_models(self._provider, execution.model)
                if self._prices.price_for(provider, model) is None
            ]
        except Exception:
            names = []
        return ", ".join(names) or "a model that may answer"

    def _known_cost(self, execution: Execution) -> Decimal:
        """What a run with a cost limit has spent. The run ends here if
        that can't be computed.

        Fail closed: a spending limit that can't be evaluated must not
        behave like "no limit".
        """
        cost = execution.cost
        if cost.total is not None:
            return cost.total
        unknown = ", ".join(
            f"{entry.provider}/{entry.model} ({entry.unknown_reason})" for entry in cost.unknown
        )
        self._limit(execution, "max_cost", f"cost unknown: {unknown}")
        raise _Terminate(
            _S.BUDGET_EXHAUSTED,
            "cost_unknown",
            f"max_cost is set but the cost of this run can't be computed: {unknown}",
        )

    def _check_cost(self, execution: Execution) -> None:
        cap = execution.limits.max_cost
        if cap is None:
            return
        total = self._known_cost(execution)
        currency = execution.cost.currency
        if total > cap:
            spent, allowed = format_money(total), format_money(cap)
            self._limit(execution, "max_cost", f"{spent} > {allowed} {currency}")
            whose = (
                " (what the workspace's budget had left for this run)"
                if execution.budget_cap is not None and cap == execution.budget_cap
                else ""
            )
            raise _Terminate(
                _S.BUDGET_EXHAUSTED,
                "max_cost",
                f"cost budget of {allowed} {currency} exceeded{whose}",
            )

    def _check_cancel(
        self, execution: Execution, cancel: CancellationToken, *, stop: bool = False
    ) -> None:
        """End the run if it was cancelled. With ``stop``, ask the stop check too.

        The stop check is asked at the points that start something: a model
        call or a tool call. A check that fails counts as a stop: "can't
        tell whether a person asked for everything to halt" is not "go on".
        """
        if cancel.cancelled:
            execution.cancel_source = cancel.source or "caller"
            raise _Terminate(_S.CANCELLED, "cancelled", cancel.reason or "cancelled")
        if stop and self._stop_check is not None:
            try:
                reason = self._stop_check()
            except Exception as exc:
                reason = f"the stop check failed ({type(exc).__name__})"
            if reason:
                execution.cancel_source = STOP_SOURCE
                self._limit(execution, "stop", reason)
                raise _Terminate(_S.CANCELLED, STOPPED, reason)

    def _limit(self, execution: Execution, limit: str, detail: str) -> None:
        self._emit(execution, EventType.LIMIT_REACHED, limit=limit, detail=detail)

    def _transition(self, execution: Execution, target: ExecutionState) -> None:
        previous = execution.transition(target)
        self._emit(
            execution, EventType.STATE_CHANGED, **{"from": previous.value, "to": target.value}
        )

    def _finish(
        self,
        execution: Execution,
        state: ExecutionState,
        code: str | None = None,
        message: str | None = None,
    ) -> None:
        if execution.state.is_terminal:  # already finished, e.g. completed then cancelled
            return
        execution.error_code, execution.error_message = code, message
        self._transition(execution, state)
        usage = execution.usage_summary()
        # One event carries the whole account (per-model usage and cost), so a
        # consumer never has to add up model.responded events to get it.
        self._emit(execution, EventType.USAGE_REPORTED, **usage, cost=execution.cost_summary())
        summary = {
            "iterations": execution.iterations,
            "tool_calls": execution.tool_calls,
            "model_calls": usage["model_calls"],
            "input_tokens": usage["input_tokens"],
            "output_tokens": usage["output_tokens"],
        }
        if state is _S.COMPLETED:
            self._emit(execution, EventType.EXECUTION_COMPLETED, result=execution.result, **summary)
        else:
            self._emit(
                execution,
                EventType.EXECUTION_FAILED,
                state=state.value,
                code=code,
                message=message,
                **summary,
            )

    def _abort(self, execution: Execution, error: BaseException) -> None:
        """End an execution after an unexpected failure of the harness itself.

        The message names the exception type and nothing else. The details
        are internals, and they may contain untrusted text.
        """
        message = f"the runtime failed unexpectedly ({type(error).__name__})"
        if not execution.state.is_terminal:
            with contextlib.suppress(Exception):
                self._finish(execution, _S.FAILED, INTERNAL_ERROR, message)
                return
        # Reaching this line means _finish itself failed, now or in the
        # handler that called it: the state may or may not have changed, and
        # the terminal event was not published. Do the least that keeps the
        # two promises, a terminal state and a terminal event.
        if not execution.state.is_terminal:
            execution.state, execution.finished_at = _S.FAILED, datetime.now(UTC)
            execution.error_code, execution.error_message = INTERNAL_ERROR, message
        counters = {"iterations": execution.iterations, "tool_calls": execution.tool_calls}
        with contextlib.suppress(Exception):
            if execution.state is _S.COMPLETED:
                self._emit(
                    execution, EventType.EXECUTION_COMPLETED, result=execution.result, **counters
                )
            else:
                self._emit(
                    execution,
                    EventType.EXECUTION_FAILED,
                    state=execution.state.value,
                    code=execution.error_code,
                    message=execution.error_message,
                    **counters,
                )

    # ================================================================ audit
    async def _record(self, execution: Execution, type_: str, **data: object) -> bool:
        """Append one record to the audit log. False if it could not be written.

        True without a log: there is nothing to fail. The write runs in a
        worker thread, like every other storage call. Any failure, including
        a scope the store refuses, is "not recorded": the caller decides what
        that means, and for a call that was about to run it means it doesn't.
        """
        if self._audit is None:
            return True
        audit = self._audit
        try:
            scope = Scope(user_id=execution.user_id, workspace_id=execution.workspace_id)
            entry = AuditEntry(
                type=type_, actor=RUNTIME_ACTOR, execution_id=execution.id, data=dict(data)
            )
            await asyncio.to_thread(audit.append, scope, entry)
        except Exception as exc:
            message = exc.message if isinstance(exc, StorageError) else type(exc).__name__
            self._emit(execution, EventType.AUDIT_FAILED, record=type_, error=message)
            return False
        return True

    def _unrecorded(self, execution: Execution, call: ToolCall) -> ToolResult:
        return self._reject(
            execution,
            call,
            AUDIT_UNAVAILABLE,
            "the decision could not be written to the audit log, so the tool was not run",
        )

    def _emit(self, execution: Execution, type_: EventType, **data: object) -> None:
        seq = self._sequence.get(execution.id, 0)
        self._sequence[execution.id] = seq + 1
        self.events.publish(Event(type=type_, execution_id=execution.id, sequence=seq, data=data))


def _recordable(text: str, pattern: re.Pattern[str]) -> str:
    """``text`` if it has the expected shape, otherwise a marker and its SHA-256.

    For text the model chose that would otherwise go into the audit log as it
    is. A record can't be deleted, so free text does not go in: a name that
    is not a name is stored as its hash, which can still confirm a guess
    ("did it ask for ``shell``?") and can't carry a message.
    """
    if pattern.fullmatch(text):
        return text
    return UNRECORDABLE_PREFIX + hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _audit_subject(
    key: bytes, call: ToolCall, tool: Tool, arguments: dict[str, object]
) -> tuple[dict[str, object], bool]:
    """What an audit record says about a tool call: which, and a digest of with what.

    The arguments are validated data by now, and still not written down: the
    log can't be deleted from. It gets an HMAC-SHA256 of them under ``key``.
    With the key, "were these the arguments?" can be answered. Without it the
    digest reveals nothing, which a plain hash would not manage for small
    arguments: there are few enough of those to try them all.

    The second value is False when the arguments have no digest.
    """
    subject: dict[str, object] = {
        "tool": tool.name,
        "plugin": tool.plugin,
        "risk": tool.risk.value,
        "tool_call_id": _recordable(call.id, _RECORDABLE_CALL_ID),
    }
    try:
        subject["arguments_hmac_sha256"] = arguments_digest(key, arguments)
    except (TypeError, ValueError):
        return subject, False
    return subject, True


def _error_result(call: ToolCall, code: str, message: str) -> ToolResult:
    return ToolResult(
        tool_call_id=call.id,
        tool_name=call.name,
        content=json.dumps({"error": {"code": code, "message": message}}),
        is_error=True,
    )
