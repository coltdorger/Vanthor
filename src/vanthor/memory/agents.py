"""The agent registry and the task queue interface (ADR-0020).

A *run* (``vanthor run``) needs a person at a terminal for as long as it
lasts. An *agent* is what lets work happen without one: a stored identity
with its own configuration, a queue of tasks addressed to it, and a record
of every attempt to carry one out. This module says *what* the registry and
the queue do and has no SQL in it. The SQLite adapter is
:mod:`vanthor.memory.sqlite_agents`.

**An agent is configuration a person stored.** Which tools it may be shown,
which of them were approved beforehand, which model answers it and the limits
of each of its runs are all in :class:`AgentConfig`. Nothing in it is read
from a model, and no tool can change it.

**A task is run under a lease.** A worker does not *look for* a task and then
run it: two workers that start together would both find the same one. It
*claims* the task under the database's write lock, and the claim carries

* a **lease**: until when the task belongs to this worker. A worker that is
  alive extends it (:meth:`TaskQueue.heartbeat`). One that died stops
  extending it, and after it has run out anyone may recover the task
  (:meth:`TaskQueue.recover_expired`).
* a **lease token**: a random value written with the claim. Every later
  write by the worker names it. A worker whose lease was recovered still
  holds the old token, so its late result is refused instead of overwriting
  whatever happened to the task since (a "fencing token").

**What "at most once" means here.** Nothing can make a task run *exactly*
once across a crash: a worker that dies cannot say how far it got. So the
choice is between running it again (and maybe doing something twice) and not
running it again (and maybe not doing it). The task says which:
``max_attempts`` is how many attempts it may have, and it is 1 unless a
person asked for more. A task that has used its attempts and did not complete
is ``failed``, visibly, until a person retries it. It is never run a second
time by accident and never silently dropped.

**An attempt that did nothing, for a reason that passes, is handed back.** A
run that ended before it made its first model call *because the workspace's
budget had nothing left, the stop file appeared or the run was cancelled*
did no work and had no effect. It does not use up one of the task's attempts:
the task goes back to the queue, to be tried again later. Those three causes
are a list (:data:`HAND_BACK_CODES`), not "anything that happened early": a
run that fails before its first model call for any other reason (a session
that can't be loaded, a retrieval that fails) would fail the same way next
time, so it is a counted attempt. And a hand-back is bounded too: a task
that was handed back :data:`MAX_HAND_BACKS` times is ``failed``, visibly,
instead of being claimed forever.

**A task's ending can queue another task, by a rule a person stored**
(slice 3, :mod:`vanthor.memory.triggers`). The follow-up is queued in the
transaction that ends the task, so the two can't come apart. What bounds a
chain of them is carried on every task: how many follow-ups deep it is
(:data:`MAX_CHAIN_DEPTH`) and which task its chain began with, so that the
tasks of one chain can be counted (:data:`MAX_CHAIN_TASKS`). Nothing of the
task that ended goes into the follow-up: not its objective, not its answer.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Literal, Protocol, Self, runtime_checkable

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from vanthor.core.errors import StorageError
from vanthor.memory.store import IDENTIFIER_PATTERN, Scope

AgentStatus = Literal["enabled", "disabled"]
# ``queued``: waiting for a worker. ``running``: claimed, under a lease.
# ``completed``: a run produced an answer. ``failed``: its attempts are used
# up and none completed. ``cancelled``: a person took it out of the queue.
TaskStatus = Literal["queued", "running", "completed", "failed", "cancelled"]
TASK_STATUSES: tuple[TaskStatus, ...] = ("queued", "running", "completed", "failed", "cancelled")
# A task in one of these is over. Only a person's ``retry`` reopens it.
FINAL_STATUSES: frozenset[str] = frozenset({"completed", "failed", "cancelled"})

# How an attempt ended. The execution's terminal state, or one of two words
# for an attempt that has no execution to ask: ``running`` (not ended yet)
# and ``abandoned`` (its lease ran out: the worker died or lost the task).
RUNNING = "running"
ABANDONED = "abandoned"
COMPLETED = "completed"
LEASE_EXPIRED = "lease_expired"
# Why a delegated task was cancelled without a person naming it (ADR-0021,
# section 15 and "Review fixes (slice 2)"): the task that delegated it
# completed without waiting for it any longer, or a person cancelled its
# tree. The ``because`` of its ``task.cancelled`` record, and its
# ``error_code`` when it was cancelled at the end of a run instead of being
# queued again.
PARENT_COMPLETED = "parent_completed"
TREE_CANCELLED = "tree_cancelled"
ORPHAN_REASONS = (PARENT_COMPLETED, TREE_CANCELLED)

MAX_OBJECTIVE_CHARS = 20_000
MAX_RESULT_CHARS = 100_000
MAX_ERROR_CHARS = 500
MAX_INSTRUCTIONS_CHARS = 4_000
MAX_DESCRIPTION_CHARS = 200
MAX_AGENT_TOOLS = 64
MAX_ATTEMPTS = 10
MIN_LEASE_SECONDS = 5.0
MAX_LEASE_SECONDS = 3600.0
DEFAULT_LEASE_SECONDS = 120.0
# How long after its run's time limit a claim can still be extended. A run
# ends at its time limit, so a lease that is still being extended after this
# belongs to a worker that is stuck, and the task is recovered from it.
LEASE_GRACE_SECONDS = 60.0
# How long a task that was handed back, or is to be tried again, waits.
DEFAULT_RETRY_DELAY_SECONDS = 300.0
# Why a run that ended before its first model call may be handed back
# without using an attempt: the error codes of the causes that pass by
# themselves. ``workspace_budget``: the budget did not admit the run.
# ``stopped``: the stop file. ``cancelled``: Ctrl-C, or the caller's
# cancellation. They are the runtime's codes, written out because memory/
# imports nothing but core/ (a test holds them against the runtime's own).
BUDGET_CODE = "workspace_budget"
STOPPED_CODE = "stopped"
CANCELLED_CODE = "cancelled"
# Slice 4: the agent's own budget did not admit the run. It passes by itself
# like the workspace's does (the day ends), and it holds only this agent.
AGENT_BUDGET_CODE = "agent_budget"
# Two more causes that pass by themselves, of a task that is a stage of an
# engineering assignment (ADR-0022, section 18.12). The rest of the cost
# limit is held by the reservation of a run that has not ended: it settles
# or expires. And whether the task is a stage's task could not be read just
# now: it is looked at again, and not run as an ordinary task meanwhile.
ASSIGNMENT_HELD_CODE = "forge_cost_held"
STAGE_UNCONFIRMED_CODE = "forge_unconfirmed"
HAND_BACK_CODES: frozenset[str] = frozenset(
    {
        BUDGET_CODE,
        AGENT_BUDGET_CODE,
        STOPPED_CODE,
        CANCELLED_CODE,
        ASSIGNMENT_HELD_CODE,
        STAGE_UNCONFIRMED_CODE,
    }
)
# How often one task may be handed back before it is failed instead. Every
# hand-back is a claim: two audit records and a run row. Without a bound, a
# task whose run can never start would write those forever. Each hand-back
# also doubles the wait, so eight of them span about ten hours at the default
# delay: long enough for a daily budget to matter, short enough to end.
MAX_HAND_BACKS = 8
# The shape of a key that makes an enqueue happen only once: short and
# printable, like an identifier, with a colon allowed (``report:2026-11-26``).
DEDUPE_KEY_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$"
HANDED_BACK_TOO_OFTEN = "handed_back_too_often"
# Trends (slice 4): how an agent's runs are grouped by time, and how many
# groups one look may ask for.
TrendBy = Literal["day", "week"]
TREND_PERIODS: tuple[TrendBy, ...] = ("day", "week")
DEFAULT_TREND_PERIODS = 7
MAX_TREND_PERIODS = 90
# Where a tool that was approved beforehand came from, when it is not a
# plugin's. Parentheses can't be part of a plugin's name, so this can never
# be mistaken for one.
BUILTIN_ORIGIN = "(built-in)"
# Triggers (slice 3): the bounds on what one task's ending can set off.
# A task a person or a schedule queued is at depth 0. A task a trigger queued
# is one deeper than the task that set it off, and no trigger fires past this
# depth. So a chain is at most this many follow-ups long, and a loop of
# triggers (A sets off B, B sets off A) ends after this many.
MAX_CHAIN_DEPTH = 3
# How many triggered tasks one chain may have in all, whatever its shape.
# The depth bounds a chain's length, and this bounds its width: with several
# triggers on one agent every ending queues several tasks, and each of those
# can do the same.
MAX_CHAIN_TASKS = 10
# How many enabled triggers may listen to one agent: what one ending can
# queue at most, and what the transaction that ends a task has to look at.
MAX_TRIGGERS_PER_SOURCE = 4

# The shape of a tool name (``vanthor.tools.base``), written out because
# memory/ imports nothing but core/.
TOOL_NAME_PATTERN = r"^[a-z][a-z0-9_]{0,63}$"
# An amount of money an agent is configured with: a cost limit, a budget.
# Bounded in size and in precision. A Decimal has no bound of its own, and
# an amount is printed digit by digit: ``1e999999`` is a megabyte of zeros
# in every line that shows the agent, and in its audit record.
MAX_AMOUNT = Decimal(10) ** 12
MAX_AMOUNT_DECIMAL_PLACES = 18
Amount = Annotated[
    Decimal,
    Field(
        ge=0,
        le=MAX_AMOUNT,
        allow_inf_nan=False,
        decimal_places=MAX_AMOUNT_DECIMAL_PLACES,
    ),
]
ToolName = Annotated[str, Field(pattern=TOOL_NAME_PATTERN)]
AgentId = Annotated[str, Field(pattern=IDENTIFIER_PATTERN)]
# How many agents one agent may be allowed to delegate to (ADR-0021).
MAX_DELEGATES = 8
# The bounds of how long a task may wait for what it delegated (ADR-0021,
# section 15). A minute at least: the finest step of a worker is one start.
# A week at most: a task that waits longer is waiting for a person.
MIN_WAIT_SECONDS = 60.0
MAX_WAIT_SECONDS = 7 * 24 * 3600.0


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class AgentConfig(_Frozen):
    """What a person decided about one agent. Stored as one JSON document.

    The limits are the limits of *each run* of the agent. They are stored
    with the agent, not read from the environment of whatever starts the
    worker, so a task runs under the same bounds from a terminal, from cron
    and from Task Scheduler. The numeric bounds are those of the runtime's
    own ``ExecutionLimits``: a stored agent can't ask for more than a run
    can be given.
    """

    description: str = Field(default="", max_length=MAX_DESCRIPTION_CHARS)
    # Added to the system prompt of every run. Written by the operator: it
    # is configuration, like the system prompt itself.
    instructions: str = Field(default="", max_length=MAX_INSTRUCTIONS_CHARS)
    # None: whatever the worker's environment configures (VANTHOR_PROVIDER,
    # VANTHOR_MODEL).
    provider: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,31}$")
    model: str | None = Field(default=None, min_length=1, max_length=128)
    # The tools a run of this agent is shown. Empty means none. It only ever
    # narrows: every call still gets the workspace policy's decision.
    tools: tuple[ToolName, ...] = Field(default=(), max_length=MAX_AGENT_TOOLS)
    # Tools the operator approved beforehand. In a background run nobody can
    # be asked, so a tool that needs approval runs only if it is named here.
    preapproved: tuple[ToolName, ...] = Field(default=(), max_length=MAX_AGENT_TOOLS)
    # Where each of those tools came from when it was approved: a plugin's
    # name, or BUILTIN_ORIGIN. An approval is for a tool *of that origin*.
    # If the name later belongs to something else (a plugin was enabled that
    # brings a tool of the same name), the approval does not carry over. A
    # tool with no origin stored is not approved.
    preapproved_from: dict[ToolName, str] = Field(default_factory=dict, max_length=MAX_AGENT_TOOLS)
    max_iterations: int = Field(default=8, ge=1, le=100)
    max_tool_calls: int = Field(default=16, ge=0, le=500)
    timeout_seconds: float = Field(default=60.0, gt=0, le=3600)
    max_total_tokens: int | None = Field(default=None, gt=0)
    max_cost: Amount | None = None
    # How many attempts a task of this agent gets unless its enqueue says
    # otherwise. 1: a task whose run did not complete is never run again
    # without a person.
    max_attempts: int = Field(default=1, ge=1, le=MAX_ATTEMPTS)
    # True: a task of this agent is claimed only while no other task of it
    # is running, whatever the number of workers. For an agent whose tasks
    # must not overlap (they write the same thing, or will share memory).
    one_at_a_time: bool = False
    # What all runs of this agent may spend together in one UTC day and one
    # UTC month, in the currency of the price table (slice 4). None: no
    # budget of its own. It only narrows: the workspace's budgets still
    # apply, and the smaller remainder wins.
    budget_day: Amount | None = None
    budget_month: Amount | None = None
    # The agents a run of this one may hand a piece of work to (ADR-0021).
    # Empty: none, and its runs have no way to queue anything. A model picks
    # a name out of this list and nothing else: the list is the operator's.
    # It needs the ``delegate`` tool among ``tools`` as well, and the
    # workspace policy decides every call.
    delegates: tuple[AgentId, ...] = Field(default=(), max_length=MAX_DELEGATES)
    # How long a task of this agent waits for a task it delegated, counted
    # from the moment it was delegated (ADR-0021, section 15). After that
    # the task is run again and is shown the child as not finished. None:
    # it waits until every child is over, however long (decision 11).
    wait_at_most_seconds: float | None = Field(
        default=None, ge=MIN_WAIT_SECONDS, le=MAX_WAIT_SECONDS, allow_inf_nan=False
    )
    # The agent that checks what this agent's tasks delegate (ADR-0021,
    # section 17). When a task this agent delegated completes, the harness
    # queues a task for the agent named here: it is shown the request and
    # the answer and gives a verdict, which the delegating task's next run
    # is shown beside the answer. None: nothing is checked. A person names
    # it, and no model can: it is no argument of any tool.
    verify_with: AgentId | None = None
    # Shared context (ADR-0021, slice 4, section 18). True: when a task this
    # agent delegated completes, the harness stores its answer as a
    # *proposal* for the workspace's project knowledge. A proposal is
    # retrieved by nobody: a person accepts or rejects each one
    # (``vanthor knowledge proposals``). A person sets this, and no model
    # can: it is no argument of any tool.
    propose_knowledge: bool = False

    @model_serializer(mode="wrap")
    def _document(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        # An agent that delegates to nobody is written exactly as it was
        # before ``delegates`` existed. The audit log holds the SHA-256 of
        # an agent's document (``agent.created``, ``task.claimed``): an
        # agent stored by v0.5 must still hash to what was recorded then.
        document: dict[str, object] = handler(self)
        if not self.delegates:
            document.pop("delegates", None)
        # The same for an agent with no wait deadline: one stored by slice 1
        # must still hash to what its records hold.
        if self.wait_at_most_seconds is None:
            document.pop("wait_at_most_seconds", None)
        # And for an agent with no verifier: one stored by slice 2.
        if self.verify_with is None:
            document.pop("verify_with", None)
        # And for an agent whose delegated answers are not proposed as
        # knowledge: one stored by slice 3.
        if not self.propose_knowledge:
            document.pop("propose_knowledge", None)
        return document

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if len(set(self.delegates)) != len(self.delegates):
            raise ValueError("an agent to delegate to is named twice")
        if len(set(self.tools)) != len(self.tools):
            raise ValueError("a tool is named twice")
        extra = sorted(set(self.preapproved) - set(self.tools))
        if extra:
            raise ValueError(
                f"{', '.join(extra)} is approved beforehand but is not one of the agent's tools"
            )
        if len(set(self.preapproved)) != len(self.preapproved):
            raise ValueError("a tool is approved twice")
        stray = sorted(set(self.preapproved_from) - set(self.preapproved))
        if stray:
            raise ValueError(f"{', '.join(stray)} has an origin but is not approved beforehand")
        if any(not 1 <= len(origin) <= 64 for origin in self.preapproved_from.values()):
            raise ValueError("the origin of an approved tool must be 1 to 64 characters")
        return self


class AgentRecord(_Frozen):
    """One registered agent. Its ID is its identity and is never reused:
    an agent can be disabled, and there is no call that removes one."""

    id: str = Field(pattern=IDENTIFIER_PATTERN)
    scope: Scope
    status: AgentStatus
    config: AgentConfig
    # Replaced on every change. A worker that prepared a run with one
    # revision claims the task only if the agent still has it.
    revision: str
    created_at: datetime
    updated_at: datetime


class TaskRecord(_Frozen):
    """One task in the queue, in whatever state it is."""

    id: str = Field(pattern=IDENTIFIER_PATTERN)
    scope: Scope
    agent_id: str
    objective: str
    status: TaskStatus
    # Attempts that count against ``max_attempts``.
    attempts: int = Field(ge=0)
    max_attempts: int = Field(ge=1)
    # Every claim, counted or handed back. Numbers the task's runs.
    runs: int = Field(ge=0)
    # How often it was handed back since it was queued or last retried.
    hand_backs: int = Field(default=0, ge=0)
    # Not claimed before this moment.
    available_at: datetime
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    lease_owner: str = ""
    lease_expires_at: datetime | None = None
    # The last run's execution, answer and error. The answer is model
    # output: untrusted text, to be shown as data.
    execution_id: str = ""
    result: str | None = None
    error_code: str = ""
    error_message: str = ""
    # The key a person gave it so that it is queued only once, or "".
    dedupe_key: str = ""
    # The schedule that queued it and the firing it is for, or "" and None.
    schedule_id: str = ""
    scheduled_for: datetime | None = None
    # The trigger that queued it and the task whose ending set that off, or
    # "" for a task a person or a schedule queued.
    trigger_id: str = ""
    source_task_id: str = ""
    # The first task of the chain this one is a follow-up in ("" for a task
    # that is no follow-up), and how many follow-ups deep it is.
    chain_root: str = ""
    chain_depth: int = Field(default=0, ge=0)

    def is_due(self, now: datetime) -> bool:
        return self.status == "queued" and self.available_at <= now

    def lease_expired(self, now: datetime) -> bool:
        return (
            self.status == "running"
            and self.lease_expires_at is not None
            and self.lease_expires_at <= now
        )


class Claim(_Frozen):
    """A task this worker now holds, and what it needs to run it."""

    task: TaskRecord
    agent: AgentRecord
    # Names this claim in every later write. Never shown and never logged.
    lease_token: str = Field(min_length=16)
    # Which of the task's runs this is, from 1.
    run: int = Field(ge=1)


class TaskOutcome(_Frozen):
    """What a worker reports when a run has ended."""

    # The execution's terminal state (``completed``, ``failed``, ...).
    state: str = Field(pattern=r"^[a-z_]{1,32}$")
    execution_id: str = Field(default="", max_length=64)
    # False when the run ended before its first model call. Nothing was
    # done, and the attempt is handed back instead of counted if
    # ``error_code`` is one of HAND_BACK_CODES.
    attempted: bool = True
    # True when another attempt would end the same way whatever is tried,
    # and the worker knows it: the task then ends as failed even if it has
    # attempts left. For a run that was refused before it started for a
    # reason only a person can change (ADR-0022, section 17.11).
    final: bool = False
    # True when the run was a check the harness asked for and that is not
    # a row of ``agent_delegations`` (the review of an assignment's change
    # set, ADR-0022, section 18). Such a task sets off no trigger of its
    # agent, however it ends, like every check (ADR-0021, section 17.9: a
    # verdict causes nothing). It can only take away: a worker that sets
    # it wrongly loses a follow-up, and never gains one. Not stored.
    checking: bool = False
    result: str | None = Field(default=None, max_length=MAX_RESULT_CHARS)
    error_code: str = Field(default="", max_length=64)
    error_message: str = Field(default="", max_length=MAX_ERROR_CHARS)
    iterations: int = Field(default=0, ge=0)
    tool_calls: int = Field(default=0, ge=0)
    model_calls: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    currency: str = Field(default="", pattern=r"^([A-Z]{3})?$")
    # None when the run's cost can't be computed.
    cost: Amount | None = None
    # For ``error_code`` ``agent_budget``: the agent whose budget refused
    # the run, as the reservation named it (a delegated run is counted
    # against two). Told to the worker, and not stored with the task.
    refused_agent: str = Field(default="", max_length=64)
    # What the audit log may hold of the answer where it is proposed as
    # knowledge (ADR-0021, section 18): a digest under the audit key of the
    # text as a proposal would store it, worked out by the worker, which
    # has the key. "": no key, or no answer. Not stored with the task.
    answer_digest: str = Field(default="", pattern=r"^([0-9a-f]{64})?$")
    # The answer as it may be proposed as knowledge: in a document's form
    # (``memory.proposals.proposal_text``) and cleaned of secrets *after*
    # that, by the worker, which has the secrets. The order matters: a
    # secret spelled with a zero-width space or fullwidth letters passes a
    # cleaning of the raw answer, and the document's form spells it plainly
    # again (ADR-0021, section 18.10, H1). ``answer_digest`` is of this
    # text. None: nobody prepared one, and the store then proposes the
    # result only if a document's form would not change it. Not stored with
    # the task.
    proposable: str | None = Field(default=None, max_length=MAX_RESULT_CHARS)


class DedupeKeyPruned(StorageError):
    """An enqueue with a key that a pruned task held. Nothing was queued,
    and nothing should be: the work with this key was done, and the task
    that did it was removed since (:mod:`vanthor.memory.retention`).

    A :class:`~vanthor.core.errors.StorageError` so that a caller that does
    not know about pruning still queues nothing. A caller that does catches
    this first: for a command that is run again and again with one key it
    is the same harmless "already there" as before the prune.
    """

    def __init__(
        self, message: str, *, agent_id: str, dedupe_key: str, task_id: str, pruned_at: str
    ) -> None:
        super().__init__(message)
        self.agent_id = agent_id
        self.dedupe_key = dedupe_key
        self.task_id = task_id
        self.pruned_at = pruned_at


class Enqueued(_Frozen):
    """The answer to an enqueue with a key."""

    task: TaskRecord
    # False: the agent already had a task with this key. That task is
    # returned, and nothing was written.
    created: bool


class Fired(_Frozen):
    """A task that a trigger queued when another task ended."""

    trigger_id: str
    # The task whose ending set the trigger off.
    source_task_id: str
    # The agent the new task is for, and the task.
    agent_id: str
    task_id: str
    # How many follow-ups deep the new task is in its chain, from 1.
    depth: int = Field(ge=1)


# ``failed``: the trigger could not be handled (its stored row is not valid,
# the database refused the write). ``depth_limit`` and ``chain_limit``: the
# chain is at one of its bounds. ``target_unavailable``: the agent the task
# would be for is disabled. Whatever the kind, nothing was queued for it.
TriggerNoticeKind = Literal["failed", "depth_limit", "chain_limit", "target_unavailable"]


class TriggerNotice(_Frozen):
    """A trigger that was due when a task ended and queued nothing.

    ``message`` is the harness's words and never a stored text, except for
    the IDs in it.
    """

    trigger_id: str
    source_task_id: str
    kind: TriggerNoticeKind
    message: str


class Finished(_Frozen):
    """The answer to a worker's report."""

    # False: the claim was no longer this worker's (its lease ran out and
    # the task was recovered, or a person changed the task). Nothing was
    # written, and the task is whatever it has become since.
    accepted: bool
    task: TaskRecord | None = None
    # True: the run did nothing and did not use up an attempt.
    handed_back: bool = False
    # How many tasks the run delegated (ADR-0021). More than 0 for a run
    # that completed: its task is back in the queue and waits for them.
    delegated: int = Field(default=0, ge=0)
    # The queued tasks below this one that were cancelled in the same write,
    # because it completed without waiting for them any longer (ADR-0021,
    # section 15): nobody would read what they answer.
    abandoned: tuple[str, ...] = ()
    # Tasks below it that were running then. They can't be stopped from the
    # store: they are marked, and are cancelled instead of queued again if
    # their run does not end them.
    left_running: tuple[str, ...] = ()
    # Not empty: the task itself would have gone back to the queue, and was
    # cancelled instead because nobody waits for it any more. The reason,
    # one of ORPHAN_REASONS.
    orphaned: str = ""
    # What the task's ending set off, in the same write: the tasks triggers
    # queued, and the triggers that were due and queued nothing.
    fired: tuple[Fired, ...] = ()
    trigger_notices: tuple[TriggerNotice, ...] = ()
    # Verification (ADR-0021, section 17), all in the same write. The task
    # the harness queued to check this one's answer, and for which agent.
    verification_task: str = ""
    verification_agent: str = ""
    # Not empty: a check was due (the delegating agent names a verifier)
    # and was not queued. The reason, and a sentence for a person.
    verification_skipped: str = ""
    verification_note: str = ""
    # Not empty: this task was a check, and this is the verdict the harness
    # read from its answer. ``verdict_parsed`` is False when the answer
    # held none that could be read, which is recorded as ``unsure``.
    verdict: str = ""
    verdict_parsed: bool = True
    # Shared context (ADR-0021, section 18), in the same write. The
    # proposal the harness stored of this task's answer, for a person to
    # decide about. Or, not empty: a proposal was due (the delegating agent
    # asks for them) and was not stored. The reason, and a sentence.
    proposal: str = ""
    proposal_skipped: str = ""
    proposal_note: str = ""


class TreeCancelled(_Frozen):
    """What ``cancel_tree`` did. IDs only."""

    task: TaskRecord
    # The tasks that were queued and are cancelled now, the one named first
    # if it was one of them.
    cancelled: tuple[str, ...] = ()
    # Tasks below that are running: they were not stopped, and nothing
    # below them was touched (their run may still be about to use it). Each
    # is marked: when its run ends it is not queued again, and what is
    # queued below it is cancelled then.
    running: tuple[str, ...] = ()


class RunRecord(_Frozen):
    """One attempt at one task: a line of an agent's history."""

    task_id: str
    run: int = Field(ge=1)
    agent_id: str
    worker: str
    started_at: datetime
    finished_at: datetime | None = None
    # ``running``, ``abandoned``, or the execution's terminal state.
    outcome: str
    # Whether it used up one of the task's attempts. False for a run that
    # was handed back, and for one that completed by delegating (ADR-0021):
    # its task went back to the queue with the attempt given back.
    counted: bool = True
    execution_id: str = ""
    error_code: str = ""
    iterations: int = Field(default=0, ge=0)
    tool_calls: int = Field(default=0, ge=0)
    model_calls: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    currency: str = ""
    cost: Amount | None = None

    @property
    def seconds(self) -> float | None:
        """How long it took, or None while it has no end."""
        if self.finished_at is None:
            return None
        return max(0.0, (self.finished_at - self.started_at).total_seconds())


class QueueOverview(_Frozen):
    """The queue of one workspace at one moment, as counts (ADR-0024,
    section 7): what ``vanthor status`` shows. Nothing here is a decision:
    which task a worker takes next is asked by the worker, under its lock.
    """

    # Tasks by status, as ``(status, count)`` in the order of TASK_STATUSES.
    tasks: tuple[tuple[str, int], ...] = ()
    # Queued tasks whose time has come. The rest wait for their time (a
    # backoff, a schedule, an answer they wait for).
    due: int = Field(default=0, ge=0)
    # Running tasks whose lease has run out: the next worker takes them back.
    lease_expired: int = Field(default=0, ge=0)
    # Tasks that failed since the start of this UTC day.
    failed_today: int = Field(default=0, ge=0)
    # The run that started last, whoever's it was, and the start of the
    # oldest run still stored (a prune removes runs).
    last_run: RunRecord | None = None
    oldest_run_at: datetime | None = None

    def count(self, status: str) -> int:
        return dict(self.tasks).get(status, 0)


class Recovered(_Frozen):
    """A task taken back from a worker whose lease ran out."""

    task: TaskRecord
    worker: str
    # True: back in the queue, it has attempts left. False: failed, or
    # cancelled (``orphaned`` says why).
    requeued: bool
    # As in :class:`Finished`: why it was cancelled instead of queued again,
    # and what went with it.
    orphaned: str = ""
    abandoned: tuple[str, ...] = ()
    left_running: tuple[str, ...] = ()
    # A task that failed here has ended, and its ending sets off triggers
    # like any other: see :class:`Finished`.
    fired: tuple[Fired, ...] = ()
    trigger_notices: tuple[TriggerNotice, ...] = ()


class AgentMetrics(_Frozen):
    """What one agent's recorded runs add up to."""

    agent_id: str
    # Tasks by status, as ``(status, count)`` in the order of TASK_STATUSES.
    tasks: tuple[tuple[str, int], ...] = ()
    # Runs that have ended, by how. ``handed_back`` did nothing and are in
    # none of the others, and in none of the figures below.
    runs: int = Field(default=0, ge=0)
    completed: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)
    abandoned: int = Field(default=0, ge=0)
    handed_back: int = Field(default=0, ge=0)
    in_progress: int = Field(default=0, ge=0)
    # Seconds, over the runs that ended and were not abandoned (an abandoned
    # run has no end of its own, only the moment it was noticed).
    average_seconds: float | None = None
    longest_seconds: float | None = None
    iterations: int = Field(default=0, ge=0)
    tool_calls: int = Field(default=0, ge=0)
    model_calls: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    # The known part of the cost, per currency: two currencies are never
    # added. ``cost_unknown`` runs made model calls whose cost is not known.
    costs: tuple[tuple[str, Decimal], ...] = ()
    cost_unknown: int = Field(default=0, ge=0)
    last_run_at: datetime | None = None
    # The start of the oldest run that is counted. Runs a prune removed are
    # not: this is how far back the figures go.
    oldest_run_at: datetime | None = None

    @property
    def success_rate(self) -> float | None:
        """Completed runs out of the runs that ended, or None with none."""
        return self.completed / self.runs if self.runs else None


def bucket_start(moment: datetime, by: TrendBy) -> datetime:
    """The start of the period ``moment`` falls in: the UTC day, or the UTC
    week, which begins on Monday.

    UTC for the reason a budget's day is UTC: every process that shares the
    database agrees on it, and it never has 23 or 25 hours.
    """
    day = moment.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    return day if by == "day" else day - timedelta(days=day.weekday())


def period_starts(now: datetime, by: TrendBy, periods: int) -> tuple[datetime, ...]:
    """The starts of the last ``periods`` periods, oldest first. The last
    one is the period ``now`` is in, which is not over yet."""
    step = timedelta(days=1 if by == "day" else 7)
    current = bucket_start(now, by)
    return tuple(current - step * back for back in range(periods - 1, -1, -1))


class TrendPeriod(_Frozen):
    """One period of an agent's trend: what the runs that *started* in it
    add up to. ``metrics.tasks`` counts nothing: a task belongs to no period."""

    # ``2026-11-23`` for a day, and for a week the Monday it begins on.
    key: str
    start: datetime
    metrics: AgentMetrics


class AgentTrend(_Frozen):
    """One agent's recorded runs, period by period, oldest first. A period
    with no run is in it: a gap is something to see."""

    agent_id: str
    by: TrendBy
    periods: tuple[TrendPeriod, ...] = ()


@runtime_checkable
class AgentRegistry(Protocol):
    """Registered agents, isolated by scope. Changed only by a person's
    commands, and every change is written with its audit record in one
    transaction.

    Every method raises :class:`~vanthor.core.errors.StorageError` when the
    storage fails or the change can't be made.
    """

    def get_agent(self, scope: Scope, agent_id: str) -> AgentRecord | None: ...

    def list_agents(self, scope: Scope) -> tuple[AgentRecord, ...]: ...

    def create_agent(
        self, scope: Scope, agent_id: str, config: AgentConfig, *, actor: str, confirmation: str
    ) -> AgentRecord:
        """Register a new agent, enabled. An ID that exists is an error."""
        ...

    def update_agent(
        self,
        scope: Scope,
        agent_id: str,
        *,
        expected_revision: str,
        config: AgentConfig | None = None,
        status: AgentStatus | None = None,
        actor: str,
        confirmation: str,
    ) -> AgentRecord:
        """Change an agent's configuration or status, if it is still the
        agent the caller looked at (``expected_revision``)."""
        ...


@runtime_checkable
class TaskQueue(Protocol):
    """A durable queue of tasks, isolated by scope.

    Every method raises :class:`~vanthor.core.errors.StorageError` when the
    storage fails.
    """

    def enqueue(
        self,
        scope: Scope,
        agent_id: str,
        objective: str,
        *,
        actor: str,
        max_attempts: int | None = None,
        available_at: datetime | None = None,
    ) -> TaskRecord:
        """Add a task for a registered agent. ``max_attempts`` defaults to
        the agent's."""
        ...

    def enqueue_once(
        self,
        scope: Scope,
        agent_id: str,
        objective: str,
        *,
        dedupe_key: str,
        actor: str,
        max_attempts: int | None = None,
        available_at: datetime | None = None,
    ) -> Enqueued:
        """Add a task unless the agent ever had one with ``dedupe_key``.

        The key is the caller's name for "this piece of work". The check and
        the insert are one write, so two callers with one key get one task.
        A key is never free again: a task that completed, failed or was
        cancelled still holds it (``retry`` is how that task runs again).
        """
        ...

    def get_task(self, scope: Scope, task_id: str) -> TaskRecord | None: ...

    def list_tasks(
        self,
        scope: Scope,
        *,
        status: TaskStatus | None = None,
        agent_id: str | None = None,
        limit: int = 50,
    ) -> tuple[TaskRecord, ...]:
        """The scope's newest tasks, newest first."""
        ...

    def next_due(
        self,
        scope: Scope,
        *,
        agent_id: str | None = None,
        skip_agents: Collection[str] = (),
        skip_tasks: Collection[str] = (),
    ) -> TaskRecord | None:
        """The task a worker would claim next, changing nothing: the oldest
        queued task of an enabled agent whose time has come. ``skip_agents``
        names agents whose tasks are passed over (a worker that could not
        set up one agent's runs goes on with the others), and ``skip_tasks``
        single tasks (one that can't start for a reason of its own, which
        says nothing about its agent's other tasks). The tasks of an
        agent that runs one at a time are passed over while one is running."""
        ...

    def claim(
        self,
        scope: Scope,
        task_id: str,
        *,
        worker: str,
        agent_revision: str,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
    ) -> Claim | None:
        """Take a task, if it is still there to take.

        None when the task is no longer queued and due, or its agent is not
        enabled or is not at ``agent_revision`` any more: whatever the
        worker prepared was prepared for a different state of the world, so
        it looks again. None too when the agent runs one task at a time and
        one of its tasks is running. The claim and its audit record are one
        write.
        """
        ...

    def heartbeat(
        self,
        scope: Scope,
        task_id: str,
        lease_token: str,
        *,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
    ) -> bool:
        """Extend a claim. False when it is no longer this worker's: the
        worker must stop working on the task."""
        ...

    def finish(
        self,
        scope: Scope,
        task_id: str,
        lease_token: str,
        outcome: TaskOutcome,
        *,
        retry_delay_seconds: float = DEFAULT_RETRY_DELAY_SECONDS,
    ) -> Finished:
        """Report how a claimed task's run ended. Written only if the claim
        is still this worker's.

        A run that completed completes the task. One that did not is a
        counted attempt, unless it ended before its first model call for one
        of HAND_BACK_CODES: then the task is handed back, waits twice as
        long as after its previous hand-back, and is failed as
        ``handed_back_too_often`` at the MAX_HAND_BACKS-th.

        A task with attempts left waits before the next one, and longer each
        time (backoff): ``retry_delay_seconds`` after the first attempt,
        twice that after the second, and so on. Whatever made an attempt
        fail is given more time the more often it did.

        A task that ends for good here (``completed`` or ``failed``) sets
        off the enabled triggers of its agent, in the same write: each one
        queues one task, or says why not (``Finished.fired``,
        ``Finished.trigger_notices``). A trigger that can't be handled is a
        notice, never a reason for the report to fail.
        """
        ...

    def recover_expired(self, scope: Scope) -> tuple[Recovered, ...]:
        """Take back every task whose lease has run out.

        Its run is recorded as ``abandoned`` and counts as an attempt:
        nobody knows how far it got. The task returns to the queue if it has
        attempts left and is ``failed`` otherwise. One that fails has
        ended, and sets off its agent's triggers as in :meth:`finish`.
        """
        ...

    def cancel_task(self, scope: Scope, task_id: str, *, actor: str) -> TaskRecord:
        """Take a queued task out of the queue. Any other task is an error."""
        ...

    def cancel_tree(self, scope: Scope, task_id: str, *, actor: str) -> TreeCancelled:
        """Take a task and every queued task below it in its delegation tree
        out of the queue, in one write (ADR-0021, section 15). The task
        named may be over already: what it delegated is cancelled all the
        same. A task that is running is an error when it is the one named,
        and is left alone, with everything below it, when it is further
        down."""
        ...

    def retry_task(
        self,
        scope: Scope,
        task_id: str,
        *,
        actor: str,
        effects_reviewed: bool = False,
        confirmation: str = "",
    ) -> TaskRecord:
        """Put a failed or cancelled task back in the queue with one more
        attempt, and its hand-backs counted from zero again. A person's
        decision that running it again is safe.

        A task with a recorded tool call whose outcome nobody knows
        (ADR-0031) is put back only with ``effects_reviewed``: without it
        this raises :class:`~vanthor.memory.effects.EffectsUnreviewed` and
        changes nothing. With it, those calls are marked as looked at by
        ``actor``, in the same write, and the audit record says how many
        and how the person said so (``confirmation``)."""
        ...

    def list_runs(
        self,
        scope: Scope,
        *,
        agent_id: str | None = None,
        task_id: str | None = None,
        limit: int = 50,
    ) -> tuple[RunRecord, ...]:
        """The scope's newest runs, newest first."""
        ...

    def metrics(self, scope: Scope, *, agent_id: str | None = None) -> tuple[AgentMetrics, ...]:
        """One line per registered agent (or for the one named)."""
        ...

    def trends(
        self,
        scope: Scope,
        *,
        by: TrendBy,
        periods: int = DEFAULT_TREND_PERIODS,
        agent_id: str | None = None,
    ) -> tuple[AgentTrend, ...]:
        """Each registered agent's runs (or the named one's) over the last
        ``periods`` UTC days or weeks. Only runs that are still stored."""
        ...
