"""One turn: a text in, an outcome out (ADR-0032, Phase 2, items A2 and A5).

The text is a person's, from ``vanthor run`` or ``vanthor chat``, or the
objective of a queued task, which a worker runs with nobody there.

An interface opens the stores, asks the person and shows the answer. The
runtime enforces: limits, policy, approval, audit, in that order, for every
tool call. Between the two somebody has to put a runtime together for this
turn, and that is all this module does.

* :class:`Turn` is what is asked, and what it is permitted.
* :class:`TurnParts` is what the interface opened for it.
* :func:`run_turn` builds the runtime and runs it.
* :class:`TurnResult` is how it ended.

**Nothing here has a default.** Most arguments of ``AgentRuntime`` have a
harmless one, and that is how a copy of the wiring loses something without a
sign: with no stop check nothing ever stops, with no cleaner a credential
goes to the model. Here whoever leaves one out is told by the type checker,
and by Python. An interface that has no stop check writes
``stop_check=None``, where a reader can see it.

**What a turn switches off is off, whatever the parts hold.** The switches
are applied here, once: an interface that opened too much is not thereby an
interface that permits too much. Nothing here can switch something on. A
tool still needs the policy's yes, and one of ``own_tools`` a person's.

No I/O, no settings, no environment, and nothing printed.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum

from vanthor.context.assistant import ChatContextBuilder, ChatLayers, chat_system_prompt
from vanthor.context.budget import ContextBudget
from vanthor.context.builder import ContextBuilder, agent_system_prompt
from vanthor.gateway.accounting import PriceTable
from vanthor.gateway.provider import ModelProvider
from vanthor.memory.assistant import REMEMBER_TOOL, LayerCaps
from vanthor.memory.audit import AuditLog
from vanthor.memory.delegated import DelegatedResult
from vanthor.memory.effects import EffectLog
from vanthor.memory.retrieval import Retriever
from vanthor.memory.store import Scope, SessionLog
from vanthor.memory.usage import SpendingLedger
from vanthor.observability.events import EventBus
from vanthor.runtime.agent import AgentRuntime, StopCheck
from vanthor.runtime.execution import CancellationToken, Execution, ExecutionLimits, ToolRun
from vanthor.security.execution import ExecutionPolicy
from vanthor.security.policy import Approver, PermissionPolicy
from vanthor.security.secrets import SecretBroker
from vanthor.tools.base import Tool
from vanthor.tools.registry import ToolRegistry


class Keep(StrEnum):
    """Where a turn's messages go: asked for in a :class:`Turn`, and what
    became of it in a :class:`TurnResult`."""

    STORED = "stored"
    # The next turn of this process sees it, and nothing else ever does.
    IN_MEMORY = "in_memory"
    NOTHING = "nothing"


@dataclass(frozen=True, kw_only=True, slots=True)
class ObjectiveContext:
    """The model is sent the general instructions and what fits of the
    session: one objective, as ``vanthor run`` gives it."""

    budget: ContextBudget
    max_output_tokens: int


@dataclass(frozen=True, kw_only=True, slots=True)
class TaskContext:
    """The model is sent the general instructions, then what a person wrote
    for this agent, and the objective of one task."""

    budget: ContextBudget
    max_output_tokens: int
    # The agent's standing instructions. Empty: it has none.
    instructions: str
    # What other agents answered for this task, cleaned and cut by the
    # caller (:func:`vanthor.memory.delegated.prepared`). Shown as data.
    delegated: tuple[DelegatedResult, ...]


@dataclass(frozen=True, kw_only=True, slots=True)
class ConversationContext:
    """The model is sent the assistant's instructions, what is remembered,
    and the recent turns that fit. ``layers`` is already cut to ``caps``
    (:func:`vanthor.context.assistant.fit_layers`)."""

    layers: ChatLayers
    caps: LayerCaps
    max_messages: int | None
    max_output_tokens: int


@dataclass(frozen=True, kw_only=True, slots=True)
class Turn:
    """What is asked, by whom, and what this turn is permitted."""

    scope: Scope
    text: str
    agent_id: str
    # None: a new session.
    session_id: str | None
    # The revision of the session the caller last saw. If the stored one is
    # another, the turn ends as ``session_conflict`` before the model is
    # asked. None: whatever is stored now.
    session_revision: str | None
    keep: Keep
    # False: no tool at all, neither the registry's nor ``own_tools``.
    tools: bool
    # Not offered, and denied by the policy should the model ask anyway.
    denied_tools: frozenset[str]
    # The tools of the agent whose run this is, under the ceiling of whoever
    # delegated to it: every other tool is taken away. None: the turn is a
    # person's, and no agent narrows it.
    agent_tools: frozenset[str] | None
    # Tools of which an earlier run of the same task left a call without an
    # answer, each with the sentence about that call. None of them runs
    # again in this turn without a person's yes (ADR-0031).
    unknown_outcomes: Mapping[str, str]
    # False: nothing remembered is looked up or sent, and nothing new is
    # remembered. The session's own turns are not memory in this sense.
    memory: bool
    stream: bool
    limits: ExecutionLimits
    context: ObjectiveContext | ConversationContext | TaskContext
    cancel: CancellationToken


@dataclass(frozen=True, kw_only=True, slots=True)
class TurnParts:
    """What the interface opened. None is a decision: this turn has none."""

    provider: ModelProvider
    model: str
    prices: PriceTable
    registry: ToolRegistry
    # The assistant's own tools (``remember``, ``hand_off``), built by the
    # interface for this turn. Each call of one asks a person, whatever the
    # policy has stored (ADR-0024, section 14.8).
    own_tools: tuple[Tool, ...]
    # What the workspace grants. The rest of the run's policy is built here
    # from what the turn permits (ADR-0033).
    policy: PermissionPolicy
    # Whether somebody is there who can answer. If not, no yes of the
    # approver counts but one that was given before the run.
    person: bool
    approver: Approver
    audit: AuditLog | None
    audit_key: bytes | None
    # The two places a session can be: for ``Keep.STORED`` and for
    # ``Keep.IN_MEMORY``. A turn uses the one it asks for, never the other.
    sessions: SessionLog | None
    in_memory_sessions: SessionLog | None
    knowledge: Retriever | None
    spending: SpendingLedger | None
    stop_check: StopCheck | None
    secrets: SecretBroker | None
    clean: Callable[[str], str] | None
    effects: EffectLog | None
    events: EventBus


@dataclass(frozen=True, slots=True)
class Source:
    """Something stored that the model was shown in this turn. ``kind`` is
    ``document`` for project knowledge, ``report`` for a handed-off or
    delegated task's answer, and otherwise the kind of what the assistant remembers
    (``pinned``, ``summary``, ``fact``, ``turn``)."""

    kind: str
    id: str
    title: str


@dataclass(frozen=True, slots=True)
class TurnResult:
    """How a turn ended."""

    # The runtime's own record: state, answer or error, usage and cost.
    execution: Execution
    sources: tuple[Source, ...]
    # Unlike ``execution.session_saved``, which is also true for a turn that
    # only this process remembers.
    kept: Keep

    @property
    def succeeded(self) -> bool:
        return self.execution.succeeded

    @property
    def answer(self) -> str | None:
        return self.execution.result

    @property
    def effects(self) -> tuple[ToolRun, ...]:
        """Every tool that really ran, in order, and what is known of it."""
        return tuple(self.execution.tool_runs)


async def run_turn(turn: Turn, parts: TurnParts) -> TurnResult:
    """Run one turn to its end. Never raises for what goes wrong in a turn:
    that is in the result. Raises ``ValueError`` for a turn that contradicts
    its parts."""
    layers = _layers(turn)
    execution = await _runtime(turn, parts, layers).run(
        turn.text,
        agent_id=turn.agent_id,
        session_id=turn.session_id,
        session_revision=turn.session_revision,
        user_id=turn.scope.user_id,
        workspace_id=turn.scope.workspace_id,
        cancel=turn.cancel,
        delegated=_delegated(turn),
        unknown_outcomes=turn.unknown_outcomes,
    )
    return TurnResult(
        execution=execution,
        sources=_sources(layers, execution),
        kept=turn.keep if execution.session_saved else Keep.NOTHING,
    )


def run_turn_sync(turn: Turn, parts: TurnParts) -> TurnResult:
    """For a caller with no event loop, such as the command line."""
    return asyncio.run(run_turn(turn, parts))


# ------------------------------------------------------------------ building
def _runtime(turn: Turn, parts: TurnParts, layers: ChatLayers) -> AgentRuntime:
    policy = _policy(turn, parts)
    registry = _tools(turn, parts, policy)
    return AgentRuntime(
        provider=parts.provider,
        registry=registry,
        policy=policy,
        model=parts.model,
        limits=turn.limits,
        approver=policy.approver(parts.approver),
        context=_context(turn, layers, registry),
        events=parts.events,
        prices=parts.prices,
        stream=turn.stream,
        sessions=_sessions(turn, parts),
        knowledge=parts.knowledge if turn.memory else None,
        audit=parts.audit,
        audit_key=parts.audit_key,
        spending=parts.spending,
        stop_check=parts.stop_check,
        secrets=parts.secrets,
        clean_context=parts.clean,
        effects=parts.effects,
    )


def _policy(turn: Turn, parts: TurnParts) -> ExecutionPolicy:
    return ExecutionPolicy(
        workspace=parts.policy,
        user_id=turn.scope.user_id,
        workspace_id=turn.scope.workspace_id,
        agent_tools=turn.agent_tools,
        tools=turn.tools,
        denied_tools=turn.denied_tools,
        own_tools=frozenset(tool.name for tool in _own_tools(turn, parts)),
        person=parts.person,
    )


def _own_tools(turn: Turn, parts: TurnParts) -> tuple[Tool, ...]:
    """With memory off nothing new is remembered either."""
    return tuple(tool for tool in parts.own_tools if turn.memory or tool.name != REMEMBER_TOOL)


def _tools(turn: Turn, parts: TurnParts, policy: ExecutionPolicy) -> ToolRegistry:
    """The tools this turn offers."""
    everything = ToolRegistry()
    for name in parts.registry.names():
        tool = parts.registry.get(name)
        if tool is not None:
            everything.register(tool)
    for tool in _own_tools(turn, parts):
        everything.register(tool)  # refuses a name that is taken
    return policy.offered(everything)


def _layers(turn: Turn) -> ChatLayers:
    if isinstance(turn.context, ConversationContext) and turn.memory:
        return turn.context.layers
    return ChatLayers()


def _delegated(turn: Turn) -> tuple[DelegatedResult, ...]:
    return turn.context.delegated if isinstance(turn.context, TaskContext) else ()


def _context(turn: Turn, layers: ChatLayers, registry: ToolRegistry) -> ContextBuilder:
    context = turn.context
    if isinstance(context, ObjectiveContext):
        return ContextBuilder(budget=context.budget, max_output_tokens=context.max_output_tokens)
    if isinstance(context, TaskContext):
        return ContextBuilder(
            system_prompt=agent_system_prompt(context.instructions),
            budget=context.budget,
            max_output_tokens=context.max_output_tokens,
        )
    return ChatContextBuilder(
        layers=layers,
        caps=context.caps,
        max_messages=context.max_messages,
        # The instructions name the tools this turn offers, and only those
        # (review finding R9).
        system_prompt=chat_system_prompt(registry.names()),
        max_output_tokens=context.max_output_tokens,
    )


def _sessions(turn: Turn, parts: TurnParts) -> SessionLog | None:
    if turn.keep is Keep.NOTHING:
        return None
    store = parts.sessions if turn.keep is Keep.STORED else parts.in_memory_sessions
    if store is None:
        # Running it anyway would answer and then not keep what the caller
        # believes is kept.
        raise ValueError(f"the turn is to be kept ({turn.keep}) and there is no store for that")
    return store


def _sources(layers: ChatLayers, execution: Execution) -> tuple[Source, ...]:
    return (
        *(Source(item.kind, item.id, item.label) for item in layers.items),
        *(
            Source("report", report.task_id, report.agent_id)
            for report in (*layers.reports, *execution.delegated)
        ),
        *(Source("document", chunk.ref, chunk.title) for chunk in execution.knowledge),
    )
