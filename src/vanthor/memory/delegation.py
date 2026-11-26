"""Delegation: one agent's task asking another agent for a piece of work
(ADR-0021).

Until v0.6 only a person, a schedule a person stored or a trigger a person
stored could put a task in the queue (ADR-0020, decision 10). Delegation is
the first time a *model's output* does: a run calls the ``delegate`` tool,
and a task for another agent comes into being. This module says what that
is allowed to mean, and has no SQL in it. The SQLite adapter is
:mod:`vanthor.memory.sqlite_delegation`.

**Who authorized the child.** A person did, beforehand, in two stored and
audited decisions: the delegating agent's ``delegates`` list names the
agents it may hand work to, and each of those agents was registered with its
own tools and limits. A model picks *one name out of that list* and writes
the objective. It chooses nothing else.

**Authority never widens.** A child task carries a *ceiling*
(:class:`Authority`): what the run that delegated it could itself do. The
child's run gets its own agent's stored configuration, narrowed by that
ceiling: the tools both have, the pre-approvals both have (for a tool of the
same origin), and the smaller of every limit. So nothing a prompt injection
gains by making an agent delegate is something the agent could not have
done in its own run. The ceiling is worked out by the store, under the
write lock, from stored rows. No caller hands one in.

**The work is bounded** in four ways, all counted under the write lock:
how deep a child may be (:data:`MAX_DELEGATION_DEPTH`), how many children
one run may queue (:data:`MAX_DELEGATIONS_PER_RUN`), how many one task may
have over all its runs (:data:`MAX_DELEGATIONS_PER_TASK`) and how many
tasks one tree may hold (:data:`MAX_TREE_TASKS`). An agent that is already
above a task in its tree is refused as a target, so no loop of agents can
form.

**A delegated task belongs to its parent's chain.** A trigger (ADR-0020,
slice 3) can queue a task when a delegated task ends, and that task can
delegate again: two mechanisms, each with bounds that the other one would
start afresh. So there is one count for both. A delegated task carries its
parent's chain (the task a person or a schedule queued, and how many
follow-ups deep it is), and a chain holds at most ``MAX_CHAIN_TASKS`` tasks
however they came to be. A delegation into a full chain is refused
(``chain_limit``), and a trigger after a delegated task meets the depth and
the count its parent's chain already has.

**The ceiling is a floor of caution, not the whole check.** It is what the
asking run could do *when it asked*. When the child runs, it is narrowed
once more by what every agent above it in the tree may do *now*
(:func:`narrowed_by_tree`): a tool, an approval or a limit a person has
taken away since is taken away from work that is still queued.

**Several children, and how long they are waited for** (slice 2, section
15 of the ADR). One run may queue up to :data:`MAX_DELEGATIONS_PER_RUN`
children. Its task waits for all of them. With a deadline stored for the
delegating agent (``AgentConfig.wait_at_most_seconds``), each child's row
carries the moment until which it is waited for (``wait_until``), worked
out by the store when the child is queued and never changed afterwards.
Past it the child no longer holds its parent: the parent is run again and
is shown that child as not finished.

**A check is a task of the same tree** (slice 3, section 17). Where the
delegating agent names a verifier, the harness queues a task for it when a
child completes: a row like a delegated task's, under the same parent, with
``verifies`` naming the child. It counts against the tree and the chain,
and not against what a *model* may ask for per run and per task. See
:mod:`vanthor.memory.verification`.

**A task that delegated is not over.** The runtime can't suspend a run
(ADR-0020, section 12.6), so the run *ends*, and its task goes back to the
queue instead of being completed. It is not due while a child of it is
unfinished. Its next run starts from the beginning, with an empty
conversation, and is shown the children's answers as delimited, untrusted
data (:mod:`vanthor.memory.delegated`).
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal
from typing import Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from vanthor.memory.agents import (
    MAX_AGENT_TOOLS,
    AgentConfig,
    Amount,
    ToolName,
)
from vanthor.memory.delegated import ChildStatus
from vanthor.memory.store import Scope

# The name of the tool a run delegates with. A built-in name: the workspace
# policy decides every call of it like any other tool's.
DELEGATE_TOOL = "delegate"
# Who the audit log names for a task a delegation queued. A person stored
# the list the target was picked from (that is the agent's own record), and
# the delegation queued the task.
DELEGATION_ACTOR = "delegation"
# A task a person, a schedule or a trigger queued is at depth 0. A task it
# delegates is at 1, and that one's at 2. Nothing is delegated deeper.
MAX_DELEGATION_DEPTH = 2
# How many children one run may queue. It was 1 in slice 1. Slice 2
# (ADR-0021, section 15) made it 3: "parallel work" is one run handing out
# several pieces that do not depend on each other. Three and not four, so
# that a task which used a whole run's worth can still ask once more
# (``MAX_DELEGATIONS_PER_TASK``), and well inside ``MAX_TREE_TASKS``.
MAX_DELEGATIONS_PER_RUN = 3
# How many children one task may have over all its runs. Every delegating
# run puts its task back in the queue for one more run, so this is also how
# often delegation can make a task run again.
MAX_DELEGATIONS_PER_TASK = 4
# How many tasks one tree may hold, the first one included, whatever its
# shape. One task a person queued leads to at most this many minus one more.
MAX_TREE_TASKS = 8
# A delegated objective is model output. It is bounded well below what a
# person may type (``MAX_OBJECTIVE_CHARS``).
MAX_DELEGATED_OBJECTIVE_CHARS = 4_000


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Authority(_Frozen):
    """What a run may do at most: the ceiling a delegated task carries.

    It is what the run that delegated could do. Stored with the child as one
    JSON document, and validated when it is read: a ceiling that does not
    validate fails its task, it is never replaced by "no ceiling".
    """

    tools: tuple[ToolName, ...] = Field(default=(), max_length=MAX_AGENT_TOOLS)
    # The tools approved beforehand, each with the origin it was approved
    # for. An approval carries over only for a tool of that same origin.
    preapproved_from: dict[ToolName, str] = Field(default_factory=dict, max_length=MAX_AGENT_TOOLS)
    max_iterations: int = Field(ge=1, le=100)
    max_tool_calls: int = Field(ge=0, le=500)
    timeout_seconds: float = Field(gt=0, le=3600)
    max_total_tokens: int | None = Field(default=None, gt=0)
    max_cost: Amount | None = None


def _smaller[T: (int, Decimal)](own: T | None, ceiling: T | None) -> T | None:
    """The narrower of two optional limits. None is "no limit"."""
    if own is None:
        return ceiling
    return own if ceiling is None else min(own, ceiling)


def narrowed(config: AgentConfig, ceiling: Authority | None) -> AgentConfig:
    """``config`` as a run under ``ceiling`` may use it: never more than
    either allows. With no ceiling (a task nobody delegated) it is
    ``config`` itself.

    Tools: those both name, in the agent's own order. Pre-approvals: those
    both hold *for the same origin*. Limits: the smaller of each. Nothing
    else of the configuration is touched: instructions, provider and model
    are the agent's own.
    """
    if ceiling is None:
        return config
    allowed = set(ceiling.tools)
    tools = tuple(tool for tool in config.tools if tool in allowed)
    approved = tuple(
        tool
        for tool in config.preapproved
        if tool in allowed
        and tool in config.preapproved_from
        and ceiling.preapproved_from.get(tool) == config.preapproved_from[tool]
    )
    return AgentConfig.model_validate(
        {
            **config.model_dump(),
            "tools": tools,
            "preapproved": approved,
            "preapproved_from": {tool: config.preapproved_from[tool] for tool in approved},
            "max_iterations": min(config.max_iterations, ceiling.max_iterations),
            "max_tool_calls": min(config.max_tool_calls, ceiling.max_tool_calls),
            "timeout_seconds": min(config.timeout_seconds, ceiling.timeout_seconds),
            "max_total_tokens": _smaller(config.max_total_tokens, ceiling.max_total_tokens),
            "max_cost": _smaller(config.max_cost, ceiling.max_cost),
        }
    )


def authority_of(config: AgentConfig, ceiling: Authority | None = None) -> Authority:
    """What a run of ``config`` under ``ceiling`` may do: the ceiling of
    whatever that run delegates."""
    own = narrowed(config, ceiling)
    return Authority(
        tools=own.tools,
        preapproved_from={
            tool: own.preapproved_from[tool]
            for tool in own.preapproved
            if tool in own.preapproved_from
        },
        max_iterations=own.max_iterations,
        max_tool_calls=own.max_tool_calls,
        timeout_seconds=own.timeout_seconds,
        max_total_tokens=own.max_total_tokens,
        max_cost=own.max_cost,
    )


def narrowed_by_tree(
    config: AgentConfig, ceiling: Authority | None, above: Iterable[AgentConfig]
) -> AgentConfig:
    """``config`` as a delegated task's run may use it *now*: under the
    ceiling that was stored when it was delegated, and under what each agent
    above it in its tree may do today (``above``, in any order).

    The stored ceiling alone is a snapshot. A person who takes a tool or an
    approval from the delegating agent, or lowers a limit of it, after the
    child was queued and before it ran, means it for that child too. And
    since every step only narrows, the order of ``above`` does not matter,
    and an agent that was *given* more since changes nothing: the stored
    ceiling still holds.
    """
    result = narrowed(config, ceiling)
    for other in above:
        result = narrowed(result, authority_of(other))
    return result


class DelegationRecord(_Frozen):
    """That a task was delegated, by which run of which task, and under
    what. One row per child, written with the child."""

    task_id: str
    agent_id: str
    parent_task_id: str
    parent_agent_id: str
    # Which of the parent's runs called the tool, from 1.
    parent_run: int = Field(ge=1)
    # The first task of the tree: the one a person, a schedule or a trigger
    # queued. And how many delegations below it this task is, from 1.
    root_task_id: str
    depth: int = Field(ge=1)
    # The agent whose budget this task's runs are counted against: the agent
    # of the tree's first task.
    payer_agent_id: str
    # The ceiling, as the JSON document that was stored. Parsed by
    # :meth:`ceiling`: a row is readable even when this is not valid.
    authority: str
    created_at: datetime
    # Until when the delegating task waits for this one. None: until it is
    # over. Written with the row and never changed: a deadline that a retry
    # or a change of the agent could move would not be one.
    wait_until: datetime | None = None
    # The task whose answer this task checks (slice 3, section 17 of the
    # ADR). "": it checks nothing: it is work a run delegated. A task that
    # checks was queued by the harness, hangs under the task that waits for
    # the work, and is counted in the same tree and chain.
    verifies: str = ""

    def ceiling(self) -> Authority:
        """The stored ceiling. Raises ``ValueError`` when it is not valid:
        the task must then not run."""
        try:
            return Authority.model_validate_json(self.authority)
        except ValidationError as exc:
            raise ValueError(f"the stored authority of task {self.task_id} is not valid") from exc


# Why a delegation queued nothing. ``not_allowed``: the agent named is not
# in the delegating agent's stored list (also said for an agent that does
# not exist: a model is not told which names do). ``target_unavailable``:
# it is disabled. ``cycle``: it is the delegating agent itself, or an agent
# already above this task in its tree. ``target_budget``: it has a budget
# of its own. Not given any more since slice 2, where a delegated run is
# counted against both agents: the word stays because audit records of
# slice 1 hold it.
# ``depth_limit``, ``run_limit``, ``task_limit``, ``tree_limit``: a bound.
# ``chain_limit``: the chain this task belongs to (follow-ups a trigger
# queued and tasks that were delegated, counted together) is full.
# ``objective``: empty or too long. ``claim_lost``: the run that called is
# no longer the one that holds the task.
RefusalReason = Literal[
    "not_allowed",
    "target_unavailable",
    "cycle",
    "target_budget",
    "depth_limit",
    "run_limit",
    "task_limit",
    "tree_limit",
    "chain_limit",
    "objective",
    "claim_lost",
]


class Delegated(_Frozen):
    """The answer to a delegation. ``message`` is the harness's words and
    never a stored text, except for the IDs in it."""

    accepted: bool
    task_id: str = ""
    agent_id: str = ""
    depth: int = 0
    reason: RefusalReason | None = None
    message: str = ""


class TreeNode(_Frozen):
    """One task of a delegation tree, for a person to look at."""

    task_id: str
    agent_id: str
    status: ChildStatus
    runs: int = Field(default=0, ge=0)
    # "" and 0 for the tree's first task.
    parent_task_id: str = ""
    parent_run: int = Field(default=0, ge=0)
    depth: int = Field(default=0, ge=0)
    # True: queued, and not due because a child of it is unfinished.
    waiting: bool = False
    # True: the stored row that says who delegated this task can't be read.
    # What is shown of where it hangs in the tree is then a best guess.
    unreadable: bool = False
    error_code: str = ""
    created_at: datetime | None = None
    finished_at: datetime | None = None
    # Until when the task that delegated this one waits for it. None: until
    # it is over, and always for the tree's first task.
    wait_until: datetime | None = None
    # For a task that checks another's answer (section 17): the task it
    # checks, and the verdict the harness read ("" while there is none).
    verifies: str = ""
    verdict: str = ""
    verdict_parsed: bool = True
    # Not 0: this task's answer and the answers of the other tasks of the
    # tree with this number were given to the same request of the same task
    # and do not agree (section 18, :mod:`vanthor.memory.conflicts`). The
    # numbers count through the tree. ``conflict_kind`` says how:
    # ``answers`` or ``verdicts``.
    conflict: int = Field(default=0, ge=0)
    conflict_kind: str = ""


@runtime_checkable
class Delegations(Protocol):
    """The one thing code below the command line may do to the queue.

    Raises :class:`~vanthor.core.errors.StorageError` when the storage
    fails. A delegation that is not allowed is not an error: it is an
    answer, and it is recorded.
    """

    def delegate(
        self,
        scope: Scope,
        parent_task_id: str,
        lease_token: str,
        *,
        agent_id: str,
        objective: str,
        objective_digest: str = "",
    ) -> Delegated:
        """Queue ``objective`` for ``agent_id`` as a child of the task the
        caller holds, if every rule of this module allows it. The check, the
        task, the delegation's row and the audit record are one write.
        ``objective_digest`` is what the audit record holds of the text."""
        ...
