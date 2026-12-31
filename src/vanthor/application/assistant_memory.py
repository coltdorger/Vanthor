"""What one open conversation remembers: collected for a turn, kept up after it.

The use case behind ``vanthor chat``'s memory (ADR-0024, section 14;
ADR-0032, "What item A4 moved"). An interface opens the stores and hands
them over in :class:`MemoryParts`. :class:`AssistantMemory` then says what a
turn is sent (:meth:`AssistantMemory.collect`), what of it is done with
(:meth:`AssistantMemory.sent`), and does what is owed after an answer
(:meth:`AssistantMemory.after_turn`): embeddings, and a summary of the turns
that no longer fit.

**What it needs of a store is written here, and it is little.** The
protocols below name the methods this module calls and no others. None of
them deletes, edits or pins a memory, stores a fact, or changes who work may
be handed to: those belong to a person's command, and code here can't reach
them by accident because the type doesn't have them.

**A transaction belongs to the store that keeps the promise.** That a
summary, its pieces and the mark are stored together or not at all, and only
if the conversation is still the one that was read, is one method of the
store (``store_summary``). This module never holds a transaction, and never
does in two calls what has to be true at once.

**It prints nothing.** What the person should hear is a :data:`Notice`: what
happened, in facts. The words, and which command to name, are the
interface's.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, Protocol

from vanthor.context.assistant import (
    ChatLayers,
    MemoryItem,
    SummaryContextBuilder,
    summary_objective,
    unlabelled,
)
from vanthor.context.budget import ContextBudget, fit_to_budget
from vanthor.core.errors import SessionConflict, StorageError, VanthorError
from vanthor.core.messages import Role
from vanthor.gateway.accounting import PriceTable
from vanthor.gateway.provider import ModelProvider
from vanthor.memory.assistant import (
    MAX_PIECE_CHARS,
    MAX_SUMMARY_CHARS,
    MAX_SUMMARY_INPUT_CHARS,
    Fact,
    Found,
    Handoff,
    LayerCaps,
    NewPiece,
    Piece,
    PieceRole,
    Summary,
)
from vanthor.memory.audit import AuditLog
from vanthor.memory.delegated import DelegatedResult, prepared
from vanthor.memory.knowledge import ChunkVector, chunk_text
from vanthor.memory.recall import RecallView
from vanthor.memory.retrieval import Embedder, KnowledgeRetriever
from vanthor.memory.store import LoadedSession, Scope, StoredMessage
from vanthor.memory.usage import SpendingLedger
from vanthor.runtime.agent import AgentRuntime, StopCheck
from vanthor.runtime.execution import CancellationToken, Execution, ExecutionLimits
from vanthor.security.policy import PermissionPolicy
from vanthor.tools.registry import ToolRegistry

# How many pieces the assistant's own retrieval brings back for one line.
RECALL_TOP_K = 8
MAX_STATUS_WAITING = 8
SUMMARY_AGENT = "assistant-summary"
# The recall of no conversation. Not a name a session can have
# (``IDENTIFIER_PATTERN``), so it finds nobody's turns.
NO_SESSION = "/"


# ================================================================ what is needed
class RememberedStore(Protocol):
    """The assistant's store, as far as a conversation needs it."""

    def list_facts(self, scope: Scope) -> tuple[Fact, ...]: ...

    def get_fact(self, scope: Scope, fact_id: str) -> Fact | None: ...

    def list_summaries(
        self, scope: Scope, session_id: str | None = None
    ) -> tuple[Summary, ...]: ...

    def summary_mark(self, scope: Scope, session_id: str) -> tuple[int, str]: ...

    def store_summary(
        self,
        scope: Scope,
        session_id: str,
        *,
        text: str,
        first_position: int,
        last_position: int,
        covers_from: datetime,
        covers_to: datetime,
        pieces: Sequence[NewPiece],
        actor: str,
        revision: str,
        anchor: str = "",
    ) -> tuple[Summary, tuple[Piece, ...]]: ...

    def merge_summaries(
        self, scope: Scope, merged: Sequence[Summary], *, text: str, actor: str
    ) -> Summary: ...

    def put_vector(
        self, scope: Scope, kind: str, ref_id: str, *, model: str, vector: Sequence[float]
    ) -> None: ...

    def search(
        self, scope: Scope, session_id: str, terms: Sequence[str], *, limit: int = 20
    ) -> tuple[Found, ...]: ...

    def get_found(self, scope: Scope, session_id: str, ref_id: str) -> Found | None: ...

    def load_vectors(
        self, scope: Scope, session_id: str, *, model: str
    ) -> tuple[ChunkVector, ...]: ...

    def list_handoffs(self, scope: Scope, session_id: str) -> tuple[Handoff, ...]: ...

    def mark_reported(self, scope: Scope, handoff_id: str) -> bool: ...


class SessionReader(Protocol):
    """The conversation's turns with the revision they belong to."""

    def load_session(self, scope: Scope, session_id: str) -> LoadedSession: ...


class HandedOffTask(Protocol):
    """What is read of a queued task: these seven values. The queue's own
    types and its store are not importable here (``tests/security``)."""

    @property
    def id(self) -> str: ...

    @property
    def agent_id(self) -> str: ...

    @property
    def objective(self) -> str: ...

    @property
    def status(
        self,
    ) -> Literal["queued", "running", "completed", "failed", "cancelled"]: ...

    @property
    def result(self) -> str | None: ...

    @property
    def error_code(self) -> str: ...

    @property
    def finished_at(self) -> datetime | None: ...


class TaskReader(Protocol):
    """How a handed-off task stands. Nothing here queues or changes one."""

    def get_task(self, scope: Scope, task_id: str) -> HandedOffTask | None: ...


class Waits(Protocol):
    """One thing that waits for a person: the harness's words and two
    identifiers, never a text a model wrote."""

    @property
    def kind(self) -> str: ...

    @property
    def id(self) -> str: ...

    @property
    def what(self) -> str: ...


# ================================================================ what is said
@dataclass(frozen=True, slots=True)
class Reported:
    """A handed-off task ended, and the next turn is shown how."""

    task_id: str
    agent: str
    status: str
    finished_at: datetime | None


@dataclass(frozen=True, slots=True)
class WordsOnly:
    """The search by meaning is not available. Said once."""

    why: str


@dataclass(frozen=True, slots=True)
class NotEmbedded:
    """A text is stored without its embedding: found by words only."""

    why: str


@dataclass(frozen=True, slots=True)
class Outdated:
    """What was summarised is not what is stored any more: neither
    summaries nor recalled turns are used (:meth:`AssistantMemory.check`).
    Said when it is found, and not again while it stays so."""


@dataclass(frozen=True, slots=True)
class Summarising:
    """A model is about to be asked to summarise ``turns`` older turns."""

    turns: int
    first: datetime
    last: datetime


@dataclass(frozen=True, slots=True)
class Merging:
    """A model is about to be asked to make one summary of ``summaries``."""

    summaries: int


@dataclass(frozen=True, slots=True)
class NotSummarised:
    """No summary was stored. ``changed``: the conversation was forgotten,
    rewound or continued elsewhere meanwhile, and nothing is wrong."""

    why: str
    changed: bool


Notice = Reported | WordsOnly | NotEmbedded | Outdated | Summarising | Merging | NotSummarised


# ================================================================ what goes in
@dataclass(frozen=True, kw_only=True, slots=True)
class SummaryRun:
    """What the run that writes a summary is made of. It has no tool and no
    session, and the workspace's budget, limits and stop check as any run."""

    provider: ModelProvider
    model: str
    prices: PriceTable
    policy: PermissionPolicy
    audit: AuditLog | None
    audit_key: bytes | None
    spending: SpendingLedger | None
    stop_check: StopCheck | None
    limits: ExecutionLimits
    max_output_tokens: int
    # Around the run: the interface's way to turn "stop" into a cancellation.
    interruptible: Callable[[CancellationToken], AbstractContextManager[object]]
    # Told of the run when it is over, however it ended: what it cost.
    ran: Callable[[Execution], None]


@dataclass(frozen=True, kw_only=True, slots=True)
class MemoryParts:
    """What the interface opened, and what the person permits. As in
    :class:`~vanthor.application.turn.TurnParts`, nothing has a default."""

    scope: Scope
    session_id: str
    # False: nothing remembered is looked up, sent or made.
    memory: bool
    # False: this conversation's turns are not stored, so no summary is made.
    save: bool
    caps: LayerCaps
    max_messages: int | None
    store: RememberedStore
    # The session as it is stored, which is what summaries are made of.
    sessions: SessionReader
    # None: there is no table of tasks (yet). Asked each time.
    tasks: Callable[[], TaskReader | None]
    # What waits at the gates for a person. A gate that can't be read is
    # left out by whoever answers this.
    waiting: Callable[[], Sequence[Waits]]
    embedder: Embedder | None
    clean: Callable[[str], str]
    summary: SummaryRun
    tell: Callable[[Notice], None]


# ================================================================ what comes out
@dataclass(frozen=True, slots=True)
class Collected:
    """What a turn is sent of what is remembered, before it is cut to size.
    ``ranks``: why each found piece was found (by words, by meaning)."""

    layers: ChatLayers = field(default_factory=ChatLayers)
    ranks: tuple[tuple[str, int | None, int | None], ...] = ()
    # Which hand-off each report belongs to, by task.
    handoffs: tuple[tuple[str, str], ...] = ()


class AssistantMemory:
    """What one open conversation remembers, from its start to its end."""

    def __init__(self, parts: MemoryParts) -> None:
        self._parts = parts
        self._outdated = False
        self._summary_failed = False
        self._words_only_said = False
        self._new_facts: list[str] = []

    # ------------------------------------------------------------ hand-offs
    def open_handoffs(self) -> list[tuple[Handoff, str]]:
        """This session's handed-off tasks that were not reported yet, each
        with how its task stands."""
        parts, tasks = self._parts, self._parts.tasks()
        found: list[tuple[Handoff, str]] = []
        for handoff in parts.store.list_handoffs(parts.scope, parts.session_id):
            if handoff.kind != "agent" or handoff.reported_at is not None:
                continue
            task = None if tasks is None else tasks.get_task(parts.scope, handoff.task_id)
            found.append((handoff, "removed" if task is None else task.status))
        return found

    def reports(self, *, announce: bool) -> tuple[tuple[DelegatedResult, ...], dict[str, str]]:
        """What handed-off tasks answered since the last turn, as a model
        may be shown it, and which hand-off each belongs to.

        The answer is taken only from a task that is the one the hand-off
        queued: the same agent and the same objective. A hand-off queues an
        ordinary task through ``enqueue``, so it is never a Forge stage's
        task, and a stage's answer never comes this way (ADR-0022,
        decision 5).
        """
        parts, tasks = self._parts, self._parts.tasks()
        results: list[DelegatedResult] = []
        owners: dict[str, str] = {}
        for handoff, status in reversed(self.open_handoffs()):
            if status not in {"completed", "failed", "cancelled", "removed"}:
                continue
            task = None if tasks is None else tasks.get_task(parts.scope, handoff.task_id)
            same = (
                task is not None
                and task.agent_id == handoff.target
                and task.objective == handoff.objective
            )
            if task is None or not same:
                shown = DelegatedResult(
                    task_id=handoff.task_id,
                    agent_id=handoff.target,
                    parent_run=0,
                    status="removed" if task is None else "unreadable",
                    objective=handoff.objective,
                )
            else:
                shown = DelegatedResult(
                    task_id=task.id,
                    agent_id=task.agent_id,
                    parent_run=0,
                    status=task.status,
                    objective=handoff.objective,
                    result=task.result if task.status == "completed" else None,
                    error_code=task.error_code,
                )
            if announce:
                parts.tell(
                    Reported(
                        handoff.task_id,
                        handoff.target,
                        shown.status,
                        None if task is None else task.finished_at,
                    )
                )
            results.append(shown)
            owners[handoff.task_id] = handoff.id
        return prepared(results, parts.clean), owners

    # ------------------------------------------------------------ for a turn
    def collect(self, line: str | None, *, announce: bool) -> Collected:
        """What a turn that sends ``line`` is sent of what is remembered.
        None: no line is known yet, so nothing is searched for."""
        parts = self._parts
        if not parts.memory:
            return Collected()
        self.check()
        reports, owners = self.reports(announce=announce)
        pinned = tuple(
            MemoryItem(
                "pinned",
                fact.id,
                f"pinned note, {fact.created_at:%Y-%m-%d}",
                parts.clean(fact.text),
            )
            for fact in reversed(parts.store.list_facts(parts.scope))
            if fact.pinned
        )
        summaries: tuple[MemoryItem, ...] = ()
        if not self._outdated:
            summaries = tuple(
                MemoryItem("summary", item.id, covers(item), parts.clean(item.text))
                for item in parts.store.list_summaries(parts.scope, parts.session_id)
            )
        found, ranks = ((), ()) if line is None else self._recall(line)
        return Collected(
            ChatLayers(pinned, summaries, found, reports, self._status()),
            ranks,
            tuple(owners.items()),
        )

    def _recall(
        self, line: str
    ) -> tuple[tuple[MemoryItem, ...], tuple[tuple[str, int | None, int | None], ...]]:
        parts = self._parts
        # Facts are the workspace's and are found all the same.
        session = parts.session_id if not self._outdated else NO_SESSION
        retriever = KnowledgeRetriever(
            RecallView(parts.store, session), embedder=parts.embedder, limit=RECALL_TOP_K
        )
        result = retriever.retrieve(parts.scope, line)
        if result.degraded is not None and not self._words_only_said:
            self._words_only_said = True
            parts.tell(WordsOnly(result.degraded))
        return (
            tuple(
                MemoryItem(
                    "fact" if hit.document_id.startswith("fct_") else "turn",
                    hit.document_id,
                    parts.clean(hit.title),
                    parts.clean(hit.text),
                )
                for hit in result.hits
            ),
            tuple((hit.document_id, hit.lexical_rank, hit.semantic_rank) for hit in result.hits),
        )

    def _status(self) -> tuple[str, ...]:
        lines = [
            f"handed-off task {handoff.task_id} for agent {handoff.target}: {status}"
            for handoff, status in self.open_handoffs()
            if status in {"queued", "running"}
        ]
        waiting = self._parts.waiting()
        lines.extend(
            f"waits for the person: {item.what} ({item.kind} {item.id})"
            for item in waiting[:MAX_STATUS_WAITING]
        )
        if len(waiting) > MAX_STATUS_WAITING:
            lines.append(f"and {len(waiting) - MAX_STATUS_WAITING} more that wait for the person")
        if waiting:
            lines.append("the person answers those with `vanthor inbox`: you can't")
        return tuple(lines)

    def sent(self, collected: Collected, reports: Sequence[DelegatedResult]) -> None:
        """A turn that was sent ``reports`` completed. Once per task: an
        answer that was in front of such a turn is not put there again."""
        owners = dict(collected.handoffs)
        for result in reports:
            owner = owners.get(result.task_id)
            if owner is not None:
                self._parts.store.mark_reported(self._parts.scope, owner)

    # ---------------------------------------------------------- is it still true
    def check(self) -> None:
        """Whether what was summarised is still what is stored.

        Summaries of turns that are not in the session any more (it was
        deleted or rewound with ``vanthor sessions``) describe a
        conversation that no longer exists: they are not sent, and nothing
        is summarised on top of them. It stays so until a person removes
        them: the harness never decides by itself that a memory is to be
        thrown away.

        Asked when a conversation is opened and **again for every turn**:
        it can stay open for hours, and be deleted in another window."""
        parts = self._parts
        if not parts.memory:
            return
        mark = parts.store.summary_mark(parts.scope, parts.session_id)
        if mark[0] == 0:
            # Nothing is summarised: never was, or a person removed it.
            self._outdated = False
        else:
            stored = parts.sessions.load_session(parts.scope, parts.session_id).messages
            self._compare(mark, stored)

    def _compare(self, mark: tuple[int, str], stored: Sequence[StoredMessage]) -> None:
        if _describes_another(mark, stored):
            if not self._outdated:
                self._parts.tell(Outdated())
            self._outdated = True
        elif mark[1]:
            # The anchor says so. A mark without one is only a count, and
            # a conversation that grows passes it without being the same.
            self._outdated = False

    # ------------------------------------------------------------ after a turn
    def fact_stored(self, fact_id: str) -> None:
        """A fact was stored in this conversation: it is embedded after the
        turn, or by :meth:`embed_facts`."""
        self._new_facts.append(fact_id)

    def after_turn(self) -> None:
        """What is owed after an answer was shown and before the next line:
        the embeddings of new facts, and a summary of the turns that no
        longer fit, when there are enough of them. It can ask a model, and
        blocks until that is done: where a loop runs, call it in a thread."""
        parts = self._parts
        self.embed_facts()
        if not (parts.memory and parts.save) or self._outdated or self._summary_failed:
            return
        try:
            self._summarise()
        except SessionConflict as exc:
            # Forgotten, rewound or continued elsewhere while the model
            # wrote. Nothing is wrong with summarising: the next turn looks
            # at the conversation as it is then.
            parts.tell(NotSummarised(exc.message, changed=True))
        except VanthorError as exc:
            self._summary_failed = True
            parts.tell(NotSummarised(exc.message, changed=False))

    def embed_facts(self) -> None:
        parts = self._parts
        pending, self._new_facts = self._new_facts, []
        self._embed(
            "fact",
            [
                (fact.id, fact.text)
                for fact_id in pending
                if (fact := parts.store.get_fact(parts.scope, fact_id)) is not None
            ],
        )

    def _embed(self, kind: str, ids_and_texts: Sequence[tuple[str, str]]) -> None:
        parts = self._parts
        if parts.embedder is None or not ids_and_texts:
            return
        try:
            vectors = parts.embedder.embed([text for _, text in ids_and_texts])
            for (ref, _text), vector in zip(ids_and_texts, vectors, strict=True):
                parts.store.put_vector(
                    parts.scope, kind, ref, model=parts.embedder.model, vector=vector
                )
        except (VanthorError, ValueError) as exc:
            parts.tell(
                NotEmbedded(exc.message if isinstance(exc, VanthorError) else type(exc).__name__)
            )

    # -------------------------------------------------------------- summaries
    def _summarise(self) -> None:
        parts = self._parts
        # With the revision these messages have: the summary is stored only
        # if the conversation is still this one when the model is done.
        loaded = parts.sessions.load_session(parts.scope, parts.session_id)
        stored = loaded.messages
        # Held against these very messages, and not against a read of its
        # own: another command may have rewound or deleted the session.
        mark = parts.store.summary_mark(parts.scope, parts.session_id)
        self._compare(mark, stored)
        if self._outdated or not stored:
            return
        room = _room_for_turns(parts.caps)
        kept = fit_to_budget(
            [item.message for item in stored],
            ContextBudget(max_messages=parts.max_messages, max_chars=room, max_knowledge_chars=0),
        )
        out_of_view = stored[: len(stored) - len(kept)]
        turns = past_turns([item for item in out_of_view if item.position >= mark[0]])
        if not turns or sum(len(turn.text) for turn in turns) < max(room // 4, 1_000):
            return
        taken: list[PastTurn] = []
        size = 0
        for turn in turns:
            if taken and size + len(turn.text) > MAX_SUMMARY_INPUT_CHARS:
                break
            taken.append(turn)
            size += len(turn.text)
        first, last = taken[0].first, taken[-1].last
        parts.tell(Summarising(len(taken), first.created_at, last.created_at))
        text = self._ask(
            "\n\n".join(turn.text for turn in taken)[:MAX_SUMMARY_INPUT_CHARS],
            "an earlier part of a conversation",
        )
        if not text:
            raise StorageError("the model returned nothing usable")
        # A piece is what one side said, word for word, and which side is
        # a column beside it: no label is written into the text, so no text
        # can carry a forged one (decision 102).
        pieces = [
            NewPiece(
                position=turn.first.position,
                said_at=turn.first.created_at,
                text=piece,
                role=role,
            )
            for turn in taken
            for role, said in turn.said
            for piece in chunk_text(said, max_chars=MAX_PIECE_CHARS)
        ]
        _summary, kept_pieces = parts.store.store_summary(
            parts.scope,
            parts.session_id,
            text=text,
            first_position=first.position,
            last_position=last.position,
            covers_from=first.created_at,
            covers_to=last.created_at,
            pieces=pieces,
            actor="assistant",
            revision=loaded.revision,
            anchor=message_anchor(last),
        )
        self._embed("turn", [(piece.id, piece.text) for piece in kept_pieces])
        self._roll_up()

    def _roll_up(self) -> None:
        """When the summaries together pass their cap, the oldest are
        summarised again into one: vaguer, and still one row a person can
        read and delete."""
        parts = self._parts
        summaries = parts.store.list_summaries(parts.scope, parts.session_id)
        if sum(len(item.text) for item in summaries) <= parts.caps.summaries or len(summaries) < 3:
            return
        oldest = list(reversed(summaries))[: max(2, len(summaries) // 2)]
        parts.tell(Merging(len(oldest)))
        text = self._ask(
            "\n\n".join(item.text for item in oldest)[:MAX_SUMMARY_INPUT_CHARS],
            "several summaries of earlier parts of a conversation, oldest first",
        )
        if text:
            parts.store.merge_summaries(parts.scope, oldest, text=text, actor="assistant")

    def _ask(self, text: str, what: str) -> str:
        """One summarising call, as a run of its own. Returns "" when
        nothing usable came back."""
        parts, run = self._parts, self._parts.summary
        runtime = AgentRuntime(
            provider=run.provider,
            registry=ToolRegistry(),
            policy=run.policy,
            audit=run.audit,
            audit_key=run.audit_key,
            model=run.model,
            limits=run.limits,
            prices=run.prices,
            context=SummaryContextBuilder(
                text=parts.clean(text), what=what, max_output_tokens=run.max_output_tokens
            ),
            spending=run.spending,
            stop_check=run.stop_check,
        )
        token = CancellationToken()
        with run.interruptible(token):
            execution = runtime.run_sync(
                summary_objective(MAX_SUMMARY_CHARS),
                agent_id=SUMMARY_AGENT,
                user_id=parts.scope.user_id,
                workspace_id=parts.scope.workspace_id,
                tools=frozenset(),
                cancel=token,
            )
        run.ran(execution)
        if not execution.succeeded:
            raise StorageError(f"the summarising call ended as {execution.state.value}")
        # Cleaned of known secrets first, cut second.
        return parts.clean(execution.result or "").strip()[:MAX_SUMMARY_CHARS]


# ================================================================ pure helpers
def _room_for_turns(caps: LayerCaps) -> int:
    """What the recent-turns layer is sure to have room for: the total less
    every other layer's cap."""
    others = caps.pinned + caps.summaries + caps.retrieved + caps.reports + caps.status
    return max(caps.total - others, caps.total // 4)


def _describes_another(mark: tuple[int, str], stored: Sequence[StoredMessage]) -> bool:
    """Whether ``mark`` was made of other messages than ``stored``.

    The mark of a session says how far it is summarised and carries the
    anchor of the last message a summary covers. It is this session's only
    while that very message is still at that position. A session that was
    deleted and begun again, or rewound and continued, has another message
    there (or none), and then every summary and recalled piece describes a
    conversation that no longer exists, however long the new one has grown
    since. Counting messages can't tell that: the count passes the old mark
    again (decision 95)."""
    through, anchor = mark
    if through == 0:
        return False
    last = next((item for item in stored if item.position == through - 1), None)
    if last is None:
        return True
    # A mark without an anchor was written before anchors existed: it is
    # held to the count alone, which is what there is.
    return bool(anchor) and message_anchor(last) != anchor


def message_anchor(item: StoredMessage) -> str:
    """What identifies one stored message of a session: a digest of its
    position, the run that wrote it and when. No text of it. Two sessions
    of one name (one deleted, one begun later) and a session before and
    after a rewind have different messages at a position, and so different
    anchors (ADR-0024, decision 95)."""
    identity = f"{item.position}\n{item.execution_id}\n{item.created_at.isoformat()}"
    return hashlib.sha256(identity.encode()).hexdigest()


def covers(summary: Summary) -> str:
    vague = "" if summary.level == 1 else f", summarised {summary.level} times"
    return (
        f"summary of turns from {summary.covers_from:%Y-%m-%d} to "
        f"{summary.covers_to:%Y-%m-%d}{vague}"
    )


@dataclass(frozen=True, slots=True)
class PastTurn:
    """One turn of a session on its way into memory. ``text`` is the turn
    as the summarising model is shown it, with a label the harness wrote in
    front of what each side said. ``said`` is what each side said, word for
    word, for the recalled pieces."""

    first: StoredMessage
    last: StoredMessage
    text: str
    said: tuple[tuple[PieceRole, str], ...]


def past_turns(stored: Sequence[StoredMessage]) -> list[PastTurn]:
    """``stored`` as turns: the person's line and the assistant's words,
    not tool calls and not tool results.

    In the transcript the only lines that begin as a speaker's line are the
    ones written here: such a beginning inside what somebody said is broken
    up (:func:`unlabelled`), so an answer can't carry a line that reads as
    the person's (decision 102)."""
    turns: list[list[StoredMessage]] = []
    for item in stored:
        if item.message.role is Role.USER or not turns:
            turns.append([])
        turns[-1].append(item)
    found: list[PastTurn] = []
    for turn in turns:
        lines: list[str] = []
        said: list[tuple[PieceRole, str]] = []
        for item in turn:
            text = (item.message.text or "").strip()
            if not text:
                continue
            if item.message.role is Role.USER:
                lines.append(f"Person ({item.created_at:%Y-%m-%d}): {unlabelled(text)}")
                said.append(("person", text))
            elif item.message.role is Role.ASSISTANT:
                lines.append(f"Assistant: {unlabelled(text)}")
                said.append(("assistant", text))
        if lines:
            found.append(PastTurn(turn[0], turn[-1], "\n".join(lines), tuple(said)))
    return found
