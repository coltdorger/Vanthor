"""What ``vanthor chat`` remembers, as it was wired before item A4 (ADR-0032).

The way back while Phase 2 moves things: ``TURN_SERVICE`` in ``cli/turns.py``
chooses between this and
:class:`vanthor.application.assistant_memory.AssistantMemory`, and a
conversation uses one of them from its start to its end. The bodies are the
ones ``cli/chat.py`` had, moved and not changed, so they keep what was found
wrong with them too (devlog of 2026-12-31). This file goes in item A6.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TextIO

from vanthor.application.assistant_memory import (
    MAX_STATUS_WAITING,
    RECALL_TOP_K,
    Collected,
    PastTurn,
    RememberedStore,
    Waits,
    covers,
    message_anchor,
    past_turns,
)
from vanthor.cli.interrupt import InterruptHandler, handling_interrupts
from vanthor.cli.worker import RunParts, read_store
from vanthor.config.settings import Settings
from vanthor.context.assistant import (
    ChatLayers,
    MemoryItem,
    SummaryContextBuilder,
    summary_objective,
)
from vanthor.context.budget import ContextBudget, fit_to_budget
from vanthor.core.errors import SessionConflict, StorageError, VanthorError
from vanthor.memory.assistant import (
    MAX_PIECE_CHARS,
    MAX_SUMMARY_CHARS,
    MAX_SUMMARY_INPUT_CHARS,
    Handoff,
    LayerCaps,
    NewPiece,
    Summary,
)
from vanthor.memory.delegated import DelegatedResult, prepared
from vanthor.memory.knowledge import chunk_text
from vanthor.memory.recall import RecallView
from vanthor.memory.retrieval import Embedder, KnowledgeRetriever
from vanthor.memory.sqlite_agents import has_agent_tables
from vanthor.memory.store import Scope, SessionLog
from vanthor.runtime.agent import AgentRuntime
from vanthor.runtime.execution import CancellationToken, Execution
from vanthor.tools.registry import ToolRegistry


class OldChatMemory:
    def __init__(
        self,
        *,
        settings: Settings,
        parts: RunParts,
        session_id: str,
        sessions: SessionLog,
        stored_sessions: SessionLog,
        store: RememberedStore,
        save: bool,
        memory: bool,
        caps: LayerCaps,
        sources: Sequence[Callable[[Path, Scope], Sequence[Waits]]],
        embedder: Embedder | None,
        stop_check: Callable[[], str | None],
        clean: Callable[[str], str],
        ran: Callable[[Execution], None],
        say: Callable[[str], None],
        err: TextIO,
    ) -> None:
        self.settings = settings
        self.parts = parts
        self.session_id = session_id
        self.sessions = sessions
        self.stored_sessions = stored_sessions
        self.store = store
        self.save = save
        self.memory = memory
        self.caps = caps
        self.sources = sources
        self.embedder = embedder
        self.stop_check = stop_check
        self.clean = clean
        self.ran = ran
        self.say = say
        self.err = err
        self.scope = settings.scope()
        self._new_facts: list[str] = []
        self._summary_failed = False
        self._stale = False
        self._degraded_said = False

    def _path(self) -> Path:
        return self.settings.database_path()

    def _mark_is_outdated(self) -> bool:
        """Whether what was summarised is not what is stored any more.

        The mark of a session says how far it is summarised and carries the
        anchor of the last message a summary covers. It is this session's
        only while that very message is still at that position. A session
        that was deleted and begun again, or rewound and continued, has
        another message there (or none), and then every summary and
        recalled piece describes a conversation that no longer exists,
        however long the new one has grown since. Counting messages can't
        tell that: the count passes the old mark again (decision 95)."""
        through, anchor = self.store.summary_mark(self.scope, self.session_id)
        if through == 0:
            return False
        stored = self.stored_sessions.load_session(self.scope, self.session_id).messages
        last = next((item for item in stored if item.position == through - 1), None)
        if last is None:
            return True
        # A mark without an anchor was written before anchors existed: it
        # is held to the count alone, which is what there is.
        return bool(anchor) and message_anchor(last) != anchor

    def check(self) -> None:
        """Summaries of turns that are not in the session any more (it was
        deleted or rewound with ``vanthor sessions``) describe a
        conversation that no longer exists: they are not sent, and nothing
        is summarised on top of them. It stays so until a person removes
        them: the harness never decides by itself that a memory is to be
        thrown away."""
        if not self.memory or not self._mark_is_outdated():
            return
        self._stale = True
        if not self.save:
            # Nothing of this conversation is stored, so nothing here is
            # to be repaired, and the command that repairs deletes turns.
            self.say(
                f"[MEMORY] The summaries and recalled turns of {self.session_id} do not "
                "match the stored conversation. They are not used here."
            )
            return
        self.say(
            f"[MEMORY] The summaries and recalled turns of {self.session_id} were made of "
            "turns that are no longer in the session (it was deleted or rewound). They are "
            "not used, and no new summary is made, until they are removed: older turns "
            "that no longer fit are simply not sent. `vanthor memory forget --session "
            f"{self.session_id}` removes them, and it also deletes the turns that are "
            "stored now."
        )

    def open_handoffs(self) -> list[tuple[Handoff, str]]:
        """This session's handed-off tasks that were not reported yet, each
        with how its task stands."""
        path = self._path()
        agents = read_store(path) if has_agent_tables(path) else None
        found: list[tuple[Handoff, str]] = []
        for handoff in self.store.list_handoffs(self.scope, self.session_id):
            if handoff.kind != "agent" or handoff.reported_at is not None:
                continue
            task = None if agents is None else agents.get_task(self.scope, handoff.task_id)
            found.append((handoff, "removed" if task is None else task.status))
        return found

    # ---------------------------------------------------------------- layers
    def reports(self, *, announce: bool) -> tuple[tuple[DelegatedResult, ...], dict[str, str]]:
        """What handed-off tasks answered since the last turn, as a model
        may be shown it, and which hand-off each belongs to.

        The answer is taken only from a task that is the one the hand-off
        queued: the same agent and the same objective. A hand-off queues an
        ordinary task through ``enqueue``, so it is never a Forge stage's
        task, and a stage's answer never comes this way (ADR-0022,
        decision 5).
        """
        path = self._path()
        agents = read_store(path) if has_agent_tables(path) else None
        results: list[DelegatedResult] = []
        owners: dict[str, str] = {}
        for handoff, status in reversed(self.open_handoffs()):
            if status not in {"completed", "failed", "cancelled", "removed"}:
                continue
            task = None if agents is None else agents.get_task(self.scope, handoff.task_id)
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
                when = (
                    f", {task.finished_at:%Y-%m-%d %H:%M} UTC"
                    if task is not None and task.finished_at is not None
                    else ""
                )
                self.say(
                    f"[HANDOFF] task {handoff.task_id} by {handoff.target}: {shown.status}{when}"
                )
            results.append(shown)
            owners[handoff.task_id] = handoff.id
        return prepared(results, self.clean), owners

    def _status(self) -> tuple[str, ...]:
        lines: list[str] = []
        for handoff, status in self.open_handoffs():
            if status in {"queued", "running"}:
                lines.append(
                    f"handed-off task {handoff.task_id} for agent {handoff.target}: {status}"
                )
        waiting = 0
        for source in self.sources:
            try:
                found = source(self._path(), self.scope)
            except VanthorError:
                continue
            for item in found:
                waiting += 1
                if waiting <= MAX_STATUS_WAITING:
                    lines.append(f"waits for the person: {item.what} ({item.kind} {item.id})")
        if waiting > MAX_STATUS_WAITING:
            lines.append(f"and {waiting - MAX_STATUS_WAITING} more that wait for the person")
        if waiting:
            lines.append("the person answers those with `vanthor inbox`: you can't")
        return tuple(lines)

    def collect(self, line: str | None, *, announce: bool) -> Collected:
        """The layers for a turn that sends ``line`` (None: no line is
        known yet, so nothing is retrieved)."""
        if not self.memory:
            return Collected()
        reports, owners = self.reports(announce=announce)
        clean = self.clean
        pinned = tuple(
            MemoryItem(
                "pinned", fact.id, f"pinned note, {fact.created_at:%Y-%m-%d}", clean(fact.text)
            )
            for fact in reversed(self.store.list_facts(self.scope))
            if fact.pinned
        )
        summaries: tuple[MemoryItem, ...] = ()
        retrieved: list[MemoryItem] = []
        ranks: list[tuple[str, int | None, int | None]] = []
        if not self._stale:
            summaries = tuple(
                MemoryItem("summary", item.id, covers(item), clean(item.text))
                for item in self.store.list_summaries(self.scope, self.session_id)
            )
        if line is not None:
            session = self.session_id if not self._stale else f"{self.session_id}.none"
            retriever = KnowledgeRetriever(
                RecallView(self.store, session), embedder=self.embedder, limit=RECALL_TOP_K
            )
            result = retriever.retrieve(self.scope, line)
            if result.degraded is not None and not self._degraded_said:
                self._degraded_said = True
                self.say(f"[MEMORY] Searching by words only: {result.degraded}")
            for hit in result.hits:
                retrieved.append(
                    MemoryItem(
                        "fact" if hit.document_id.startswith("fct_") else "turn",
                        hit.document_id,
                        clean(hit.title),
                        clean(hit.text),
                    )
                )
                ranks.append((hit.document_id, hit.lexical_rank, hit.semantic_rank))
        return Collected(
            ChatLayers(pinned, summaries, tuple(retrieved), reports, self._status()),
            tuple(ranks),
            tuple(owners.items()),
        )

    def sent(self, collected: Collected, reports: Sequence[DelegatedResult]) -> None:
        """Once per task: an answer that was in front of a turn that
        completed is not put there again."""
        owners = dict(collected.handoffs)
        for result in reports:
            owner = owners.get(result.task_id)
            if owner is not None:
                self.store.mark_reported(self.scope, owner)

    # ---------------------------------------------------------------- after a turn
    def fact_stored(self, fact_id: str) -> None:
        self._new_facts.append(fact_id)

    def after_turn(self) -> None:
        """What is owed after an answer was shown and before the next
        prompt: the embeddings of new facts, and a summary of the turns
        that no longer fit, when there are enough of them."""
        self.embed_facts()
        if not (self.memory and self.save) or self._stale or self._summary_failed:
            return
        if self._mark_is_outdated():
            # Another command rewound or deleted the session while this
            # conversation was open.
            self.check()
            return
        try:
            self._summarise()
        except SessionConflict as exc:
            # Forgotten, rewound or continued elsewhere while the model
            # wrote. Nothing is wrong with summarising: the next turn looks
            # at the conversation as it is then.
            self.say(f"[MEMORY] No summary was stored ({exc.message}).")
        except VanthorError as exc:
            self._summary_failed = True
            self.say(f"[MEMORY] No summary was stored ({exc.message}). The older turns stay.")

    def _embed(self, kind: str, ids_and_texts: Sequence[tuple[str, str]]) -> None:
        if self.embedder is None or not ids_and_texts:
            return
        try:
            vectors = self.embedder.embed([text for _, text in ids_and_texts])
            for (ref, _text), vector in zip(ids_and_texts, vectors, strict=True):
                self.store.put_vector(
                    self.scope, kind, ref, model=self.embedder.model, vector=vector
                )
        except (VanthorError, ValueError) as exc:
            message = exc.message if isinstance(exc, VanthorError) else type(exc).__name__
            self.say(f"[MEMORY] Not embedded, so found by words only: {message}")

    def embed_facts(self) -> None:
        pending, self._new_facts = self._new_facts, []
        texts = [
            (fact.id, fact.text)
            for fact_id in pending
            if (fact := self.store.get_fact(self.scope, fact_id)) is not None
        ]
        self._embed("fact", texts)

    def _ask_summary(self, text: str, what: str) -> str:
        """One summarising call, as a run of its own: no tool, no session,
        and the workspace's budget, limits, stop file and ledger as for any
        run. Returns "" when nothing usable came back."""
        runtime = AgentRuntime(
            provider=self.parts.provider,
            registry=ToolRegistry(),
            policy=self.parts.policy,
            audit=self.parts.audit,
            audit_key=self.parts.audit_key,
            model=self.parts.model,
            limits=self.settings.limits(),
            prices=self.parts.prices,
            context=SummaryContextBuilder(
                text=self.clean(text),
                what=what,
                max_output_tokens=self.settings.max_output_tokens,
            ),
            spending=self.parts.spending,
            stop_check=self.stop_check,
        )
        token = CancellationToken()
        with handling_interrupts(InterruptHandler(token, self.err, announce=True)):
            execution = runtime.run_sync(
                summary_objective(MAX_SUMMARY_CHARS),
                agent_id="assistant-summary",
                user_id=self.scope.user_id,
                workspace_id=self.scope.workspace_id,
                tools=frozenset(),
                cancel=token,
            )
        self.ran(execution)
        if not execution.succeeded:
            raise StorageError(f"the summarising call ended as {execution.state.value}")
        # Cleaned of known secrets first, cut second.
        return self.clean(execution.result or "").strip()[:MAX_SUMMARY_CHARS]

    def _summarise(self) -> None:
        # With the revision these messages have: the summary is stored only
        # if the conversation is still this one when the model is done.
        loaded = self.sessions.load_session(self.scope, self.session_id)
        stored = loaded.messages
        if not stored:
            return
        # What the recent-turns layer is sure to have room for: the total
        # less every other layer's cap.
        caps = self.caps
        room = max(
            caps.total - caps.pinned - caps.summaries - caps.retrieved - caps.reports - caps.status,
            caps.total // 4,
        )
        kept = fit_to_budget(
            [item.message for item in stored],
            ContextBudget(
                max_messages=self.settings.max_context_messages,
                max_chars=room,
                max_knowledge_chars=0,
            ),
        )
        out_of_view = stored[: len(stored) - len(kept)]
        through = self.store.summary_mark(self.scope, self.session_id)[0]
        turns = past_turns([item for item in out_of_view if item.position >= through])
        waiting = sum(len(turn.text) for turn in turns)
        if not turns or waiting < max(room // 4, 1_000):
            return
        taken: list[PastTurn] = []
        size = 0
        for turn in turns:
            if taken and size + len(turn.text) > MAX_SUMMARY_INPUT_CHARS:
                break
            taken.append(turn)
            size += len(turn.text)
        first, last = taken[0].first, taken[-1].last
        self.say(
            f"[MEMORY] Summarising {len(taken)} older turn(s) "
            f"({first.created_at:%Y-%m-%d} to {last.created_at:%Y-%m-%d}) with the chat "
            "model. The turns themselves stay stored."
        )
        transcript = "\n\n".join(turn.text for turn in taken)[:MAX_SUMMARY_INPUT_CHARS]
        text = self._ask_summary(transcript, "an earlier part of a conversation")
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
        _summary, kept_pieces = self.store.store_summary(
            self.scope,
            self.session_id,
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
        summaries = self.store.list_summaries(self.scope, self.session_id)
        if sum(len(item.text) for item in summaries) <= self.caps.summaries or len(summaries) < 3:
            return
        oldest: Sequence[Summary] = list(reversed(summaries))[: max(2, len(summaries) // 2)]
        self.say(f"[MEMORY] Summarising the {len(oldest)} oldest summaries into one.")
        text = self._ask_summary(
            "\n\n".join(item.text for item in oldest)[:MAX_SUMMARY_INPUT_CHARS],
            "several summaries of earlier parts of a conversation, oldest first",
        )
        if text:
            self.store.merge_summaries(self.scope, oldest, text=text, actor="assistant")
