"""``vanthor chat``: the assistant (ADR-0024, sections 14 and 19).

A conversation at a terminal over one stored session. You type a line, the
answer appears as it is written, and the turn is stored. It is a foreground
command like ``vanthor run``: it opens no listener and starts no process,
and when you leave it nothing of it is running. What is "always on" is the
session and its memory, not a process and not a model.

**A turn is a run.** Each line goes through the runtime's loop with the
session, the workspace's policy, its budget, the stop file and the audit
log, exactly as ``vanthor run --session`` would. What is new is around it:

* what a turn sends is built in layers with fixed caps
  (:mod:`vanthor.context.assistant`);
* three kinds of memory (:mod:`vanthor.memory.assistant`): facts a person
  approved, summaries a model wrote of older turns, and old turns that can
  be found again;
* two tools that exist only here and ask every time: ``remember`` and
  ``hand_off`` (:mod:`vanthor.agents.assistant`);
* a line that begins with ``/`` is a command to the harness and is never
  sent to the model.

This module, ``cli/memory.py`` and nothing else imports the assistant's
store. The worker, ``vanthor run`` and Forge name nothing of it.

**A hand-off queues a task.** After a person's yes at the terminal,
``hand_off`` queues one ordinary task for a stored agent through the
store's ``enqueue``, the function ``agents enqueue`` uses, with the account
of the person who said yes. It is the second place outside ``cli/agents.py``
where a task is queued for a person (the first is Forge's approval), by
founder decision 17 of ADR-0024. A hand-off to an external kind
(``claude_code``, ``cursor``, ``grok``) is simulated: a row is written and
nothing runs.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Protocol, TextIO

from vanthor.agents.assistant import (
    HandOffRefused,
    HandOffTarget,
    Queued,
    as_shown,
    hand_off_tool,
    remember_tool,
)
from vanthor.agents.external import (
    EXTERNAL_ROLES,
    DispatchRequest,
    simulated_bridges,
)
from vanthor.application import ConversationContext, Keep, Turn, TurnParts, run_turn_sync
from vanthor.cli import chat_eval, locality, security, turns
from vanthor.cli import sessions as sessions_cli
from vanthor.cli.approval import (
    ConsoleApprover,
    SharedInput,
    confirm,
    discard_pending_input,
    input_waiting,
    is_interactive,
    is_yes,
)
from vanthor.cli.interrupt import InterruptHandler, handling_interrupts
from vanthor.cli.knowledge import build_embedder
from vanthor.cli.worker import RunParts, RunUnavailable, open_store, read_store
from vanthor.config.settings import Settings, env_name
from vanthor.context.assistant import (
    ChatContextBuilder,
    ChatLayers,
    Fitted,
    MemoryItem,
    SummaryContextBuilder,
    chat_system_prompt,
    fit_layers,
    summary_objective,
    unlabelled,
)
from vanthor.context.budget import ContextBudget, fit_to_budget
from vanthor.core.errors import (
    ConfigurationError,
    SessionConflict,
    StorageError,
    VanthorError,
)
from vanthor.core.messages import Message, Role
from vanthor.gateway.accounting import format_money
from vanthor.gateway.factory import PROVIDER_NAMES_SHOWN, provider_name
from vanthor.gateway.provider import ModelProvider
from vanthor.gateway.streaming import StreamingModelProvider
from vanthor.memory.agents import AgentRecord
from vanthor.memory.assistant import (
    CHAT_TOOLS,
    DEFAULT_SESSION,
    EXTERNAL_KINDS,
    HAND_OFF_TOOL,
    MAX_FACT_CHARS,
    MAX_PIECE_CHARS,
    MAX_SUMMARY_CHARS,
    MAX_SUMMARY_INPUT_CHARS,
    MAX_TOTAL_CHARS,
    MIN_TOTAL_CHARS,
    REMEMBER_TOOL,
    Handoff,
    Inventory,
    LayerCaps,
    NewPiece,
    PieceRole,
    Summary,
    caps_for,
)
from vanthor.memory.audit import arguments_digest
from vanthor.memory.delegated import DelegatedResult, prepared
from vanthor.memory.knowledge import chunk_text
from vanthor.memory.recall import RecallView
from vanthor.memory.redaction import clean_message
from vanthor.memory.retrieval import Embedder, KnowledgeRetriever, RetrievedChunk
from vanthor.memory.sqlite_agents import has_agent_tables
from vanthor.memory.sqlite_assistant import SQLiteAssistantStore, has_assistant_tables
from vanthor.memory.store import (
    IDENTIFIER_PATTERN,
    LoadedSession,
    Scope,
    SessionRecord,
    SessionStore,
    StoredMessage,
)
from vanthor.observability.events import Event, EventBus, EventType, render, terminal_safe
from vanthor.runtime.agent import AgentRuntime
from vanthor.runtime.execution import CancellationToken, Execution, ExecutionLimits
from vanthor.security.execution import ExecutionPolicy
from vanthor.security.policy import ApprovalRequest, ApprovalResponse, Approver
from vanthor.security.secrets import redactor
from vanthor.tools.base import Tool
from vanthor.tools.registry import ToolRegistry

EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2
# A turn includes the time a person takes to read a question and answer it,
# so it is given at least this long whatever VANTHOR_TIMEOUT_SECONDS says
# (decision 89).
MIN_TURN_SECONDS = 300.0
# How many pieces the assistant's own retrieval brings back for one line.
RECALL_TOP_K = 8
MAX_STATUS_WAITING = 8
ANSWER_TAG = "VANTHOR: "
# In front of every line of an answer after its first. An answer is a
# model's text on the person's screen: without this, a line of it could be
# drawn in column 0 as the harness's own lines are (`you> `, an approval
# question), and only the harness writes there (decision 103).
ANSWER_GUTTER = "       | "
# How often one tool may be declined in one turn before the harness stops
# asking the person about it for that turn (decision 106).
MAX_DECLINES_PER_TOOL = 1
HELP = """\
  /help            this list
  /context [LINE]  what the next turn would send: each layer, its size, where each piece is from
  /why             the pieces that were in the last request, by ID
  /remember TEXT   store TEXT as a fact, exactly as typed
  /memory          what is stored, as counts
  /forget last     remove the last turn from the session
  /tasks           what this conversation handed off, and how each stands
  /cost            what this conversation used so far
  /quit            leave (also Ctrl-D)
A line that begins with / is a command to the harness and is never sent to the model."""

OpenParts = Callable[..., RunParts]


class _Waits(Protocol):
    """What the status layer reads of one thing that waits for a person
    (``cli.status.Waiting``): the harness's words and two identifiers,
    never a text a model wrote."""

    @property
    def kind(self) -> str: ...

    @property
    def id(self) -> str: ...

    @property
    def what(self) -> str: ...


# What waits at a gate, said by the command that owns the gate: handed in by
# ``cli/main.py``, as ``vanthor status`` is handed it.
Source = Callable[[Path, Scope], Sequence[_Waits]]


def add_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    chat = sub.add_parser(
        "chat",
        help="talk with the assistant: one long-lived stored conversation with a memory",
    )
    which = chat.add_mutually_exclusive_group()
    which.add_argument(
        "--session",
        metavar="NAME",
        help=f"the conversation to open (default: {DEFAULT_SESSION}, one per workspace)",
    )
    which.add_argument("--new", action="store_true", help="start a new conversation")
    chat.add_argument(
        "--no-save",
        action="store_true",
        help="store no turn, no summary and no recall of this conversation. It is still "
        "sent to the model, and what you say yes to is still stored: a fact you approve "
        "or type with /remember, and a hand-off (its task and its record)",
    )
    chat.add_argument(
        "--no-memory",
        action="store_true",
        help="send only recent turns, without notes, summaries, retrieval, task reports "
        "or status. Leave reports pending and skip summarisation",
    )
    chat.add_argument(
        "--no-tools", action="store_true", help="disable all model tools, including plugins"
    )
    chat.add_argument(
        "--deny-tool",
        action="append",
        default=[],
        metavar="NAME",
        help="remove a tool for this conversation: remember, hand_off, a built-in tool or "
        "a plugin's (repeatable)",
    )
    chat.add_argument(
        "--provider",
        type=provider_name,
        metavar="PROVIDER",
        help=f"override VANTHOR_CHAT_PROVIDER: {PROVIDER_NAMES_SHOWN}",
    )
    chat.add_argument("--model", help="override VANTHOR_CHAT_MODEL")
    chat.add_argument(
        "--no-stream", action="store_true", help="print each answer whole instead of live"
    )
    chat.add_argument(
        "--context-chars",
        type=int,
        metavar="N",
        help=f"override {env_name('chat_context_chars')}: the most one turn sends",
    )
    actions = chat.add_subparsers(dest="action")
    allow = actions.add_parser(
        "allow", help="let hand_off hand work to an agent (it still asks every time)"
    )
    allow.add_argument("name", metavar="AGENT")
    allow.add_argument(
        "--external",
        action="store_true",
        help=f"AGENT is an external kind ({', '.join(EXTERNAL_KINDS)}): simulated in v0.8",
    )
    allow.add_argument(
        "--yes", action="store_true", help="confirm without being asked (no terminal)"
    )
    disallow = actions.add_parser("disallow", help="take an agent off hand_off's list")
    disallow.add_argument("name", metavar="AGENT")
    allowed = actions.add_parser("allowed", help="whom hand_off may hand work to")
    allowed.add_argument("--json", action="store_true", help="print JSON")
    evaluate = actions.add_parser(
        "eval",
        help="run the fixed dispatch evaluation against the chat model and score it",
    )
    evaluate.add_argument(
        "--cost-cap",
        metavar="AMOUNT",
        help="the most the whole evaluation may cost, in the price table's currency "
        "(default 0.50). Needed for any provider that is not the mock",
    )
    evaluate.add_argument("--case", action="append", default=[], metavar="ID", help="only these")
    evaluate.add_argument("--json", action="store_true", help="print JSON")
    evaluate.add_argument("--list", action="store_true", help="print the cases and exit")


def chat_settings(args: argparse.Namespace, settings: Settings) -> Settings:
    """The settings of the conversation: the chat route, then the flags."""
    chosen = settings.for_chat()
    overrides: dict[str, object] = {}
    if getattr(args, "provider", None) is not None:
        overrides["provider"] = args.provider
        if getattr(args, "model", None) is None and settings.chat_model is None:
            overrides["model"] = settings.model
    if getattr(args, "model", None) is not None:
        overrides["model"] = args.model
    if getattr(args, "context_chars", None) is not None:
        overrides["chat_context_chars"] = args.context_chars
    if not overrides:
        return chosen
    try:
        return Settings.model_validate({**chosen.model_dump(), **overrides})
    except ValueError as exc:
        raise ConfigurationError(f"invalid option: {exc}") from exc


def run(
    args: argparse.Namespace,
    settings: Settings,
    out: TextIO,
    err: TextIO,
    stdin: TextIO,
    *,
    open_parts: OpenParts,
    stop_reason: Callable[[], str | None],
    sources: Sequence[Source] = (),
    provider: ModelProvider | None = None,
    approver: Approver | None = None,
) -> int:
    """``provider`` and ``approver`` replace the configured model and the
    terminal's question: for tests, which have neither."""
    try:
        if args.action in {"allow", "disallow", "allowed"}:
            return _targets(args, settings, out, err, stdin)
        chosen = chat_settings(args, settings)
        if args.action == "eval":
            if args.no_tools and not args.list:
                raise ConfigurationError("chat eval requires hand_off and cannot use --no-tools")
            return chat_eval.run(
                args,
                chosen,
                out,
                err,
                open_parts=open_parts,
                stop_reason=stop_reason,
                provider=provider,
            )
        return _converse(
            args,
            chosen,
            out,
            err,
            stdin,
            open_parts=open_parts,
            stop_reason=stop_reason,
            sources=sources,
            provider=provider,
            approver=approver,
        )
    except ConfigurationError as exc:
        print(terminal_safe(f"error: {exc.message}"), file=err)
        return EXIT_USAGE
    except (StorageError, RunUnavailable) as exc:
        message = exc.message if isinstance(exc, StorageError) else str(exc)
        print(terminal_safe(f"error: {message}", keep="\n"), file=err)
        return EXIT_FAILED


# ==================================================================== allow list
def _digest(settings: Settings) -> Callable[[str], str]:
    key = security.open_argument_key(settings.database_path())
    return lambda text: arguments_digest(key, text)


def open_assistant(settings: Settings) -> SQLiteAssistantStore:
    """The assistant's store, for writing. Creates and migrates the database."""
    return SQLiteAssistantStore(settings.database_path(), digest=_digest(settings))


def read_assistant(settings: Settings) -> SQLiteAssistantStore | None:
    """The assistant's store for a command that only looks, or None when
    nothing was ever stored. Creates and migrates nothing."""
    path = settings.database_path()
    return SQLiteAssistantStore(path, read_only=True) if has_assistant_tables(path) else None


def _targets(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    scope = settings.scope()
    if args.action == "allowed":
        reader = read_assistant(settings)
        targets = () if reader is None else reader.list_targets(scope)
        if args.json:
            shown = [
                {
                    "name": target.name,
                    "kind": target.kind,
                    "simulated": target.kind == "external",
                    "added_at": target.added_at.isoformat(),
                    "added_by": target.added_by,
                }
                for target in targets
            ]
            print(json.dumps(shown, indent=2), file=out)
            return EXIT_OK
        print(terminal_safe(f"hand_off may hand work to, for {scope}:"), file=out)
        for target in targets:
            what = "external, SIMULATED: nothing runs" if target.kind == "external" else "agent"
            print(
                terminal_safe(
                    f"  {target.name:<24} {what}  (allowed {target.added_at:%Y-%m-%d} by "
                    f"{target.added_by})"
                ),
                file=out,
            )
        if not targets:
            print("  (nobody: `vanthor chat allow AGENT` adds one)", file=out)
        return EXIT_OK
    name: str = args.name
    if args.action == "disallow":
        reader = read_assistant(settings)
        if reader is None or all(target.name != name for target in reader.list_targets(scope)):
            print(terminal_safe(f"Nothing to change: {name} is not on the list."), file=out)
            return EXIT_OK
        open_assistant(settings).remove_target(scope, name, actor=security.actor())
        print(terminal_safe(f"hand_off may no longer hand work to {name} for {scope}."), file=out)
        return EXIT_OK
    # allow
    if args.external:
        if name not in EXTERNAL_KINDS:
            print(
                terminal_safe(
                    f"error: {name} is not an external kind. They are: {', '.join(EXTERNAL_KINDS)}"
                ),
                file=err,
            )
            return EXIT_USAGE
        what = (
            f"the external kind {name}. In v0.8 it is SIMULATED: a request is recorded and "
            "no agent is started"
        )
    else:
        if name in EXTERNAL_KINDS:
            print(
                terminal_safe(
                    f"error: {name} is an external kind of agent: allow it with --external "
                    "(it is simulated in v0.8)"
                ),
                file=err,
            )
            return EXIT_USAGE
        path = settings.database_path()
        agent = read_store(path).get_agent(scope, name) if has_agent_tables(path) else None
        if agent is None:
            print(
                terminal_safe(
                    f"error: there is no agent {name} for {scope} (see `vanthor agents list`)"
                ),
                file=err,
            )
            return EXIT_FAILED
        what = (
            f"agent {name}. A task the assistant words runs with that agent's own stored "
            "tools, approvals, budget and provider"
        )
    reader = read_assistant(settings)
    if reader is not None and any(target.name == name for target in reader.list_targets(scope)):
        print(terminal_safe(f"Nothing to change: {name} is already on the list."), file=out)
        return EXIT_OK
    approved, method = confirm(
        f"Let the assistant's hand_off tool hand work to {what}, for {scope}? It still asks "
        "at the terminal every time.",
        stdin=stdin,
        err=err,
        assume_yes=args.yes,
    )
    if not approved:
        reason = (
            "there is no terminal to ask on: use --yes to confirm"
            if method == "non_interactive"
            else "not confirmed"
        )
        print(f"Nothing was changed ({reason}).", file=err)
        return EXIT_FAILED
    open_assistant(settings).allow_target(
        scope, name, "external" if args.external else "agent", actor=security.actor()
    )
    print(terminal_safe(f"hand_off may hand work to {name} for {scope}."), file=out)
    return EXIT_OK


# ==================================================================== a conversation
class EphemeralSessions:
    """The session of a ``--no-save`` conversation: in this process only.

    A :class:`SessionStore` that keeps nothing on disk. It is what keeps a
    conversation that stores nothing a conversation: the next line still
    sees the turns before it.
    """

    def __init__(self, clean: Callable[[str], str] | None = None) -> None:
        self._messages: dict[str, list[StoredMessage]] = {}
        self._clean = clean

    def load_session(self, scope: Scope, session_id: str) -> LoadedSession:
        return LoadedSession(messages=tuple(self._messages.get(session_id, ())))

    def load_messages(self, scope: Scope, session_id: str) -> tuple[StoredMessage, ...]:
        return tuple(self._messages.get(session_id, ()))

    def append_messages(
        self,
        scope: Scope,
        session_id: str,
        *,
        execution_id: str,
        messages: Sequence[Message],
        expected_count: int,
        title: str,
        expected_revision: str | None = None,
    ) -> SessionRecord:
        if self._clean:
            messages = tuple(clean_message(message, self._clean) for message in messages)
        held = self._messages.setdefault(session_id, [])
        now = datetime.now().astimezone()
        for message in messages:
            held.append(
                StoredMessage(
                    position=len(held),
                    execution_id=execution_id,
                    created_at=now,
                    message=message,
                )
            )
        return SessionRecord(
            id=session_id,
            scope=scope,
            title=title[:80],
            created_at=now,
            updated_at=now,
            message_count=len(held),
        )

    def get_session(self, scope: Scope, session_id: str) -> SessionRecord | None:
        return None

    def list_sessions(self, scope: Scope, *, limit: int = 50) -> tuple[SessionRecord, ...]:
        return ()

    def rename_session(self, scope: Scope, session_id: str, title: str) -> bool:
        return False

    def delete_session(self, scope: Scope, session_id: str) -> bool:
        return self._messages.pop(session_id, None) is not None

    def rewind_session(self, scope: Scope, session_id: str, *, turns: int = 1) -> int:
        held = self._messages.get(session_id, [])
        starts = [index for index, item in enumerate(held) if item.message.role is Role.USER]
        if not starts:
            return 0
        removed = len(held) - starts[-1]
        del held[starts[-1] :]
        return removed


class ChatSink:
    """What a person sees of a turn: the answer as it is written, on
    ``out``, and a line on ``err`` for each thing a tool did.

    Streamed text is untrusted and arrives in pieces of any size, so every
    piece goes through ``terminal_safe`` character by character: an escape
    sequence cut in two by a piece boundary is two harmless halves.
    """

    _SHOWN = frozenset(
        {
            EventType.TOOL_REQUESTED,
            EventType.TOOL_COMPLETED,
            EventType.TOOL_FAILED,
            EventType.TOOL_REJECTED,
            EventType.POLICY_DENIED,
            EventType.MODEL_RETRY,
            EventType.LIMIT_REACHED,
            EventType.KNOWLEDGE_DEGRADED,
            EventType.CONTEXT_TRIMMED,
        }
    )

    def __init__(self, out: TextIO, err: TextIO, *, live: bool) -> None:
        self._out = out
        self._err = err
        self._live = live
        self._text = ""
        self._open = False
        self._new_line = False

    def handle(self, event: Event) -> None:
        if event.type is EventType.MODEL_INVOKED:
            self._close()
            self._text = ""
            return
        if event.type is EventType.MODEL_DELTA:
            if self._live:
                self._write(str(event.data.get("text", "")))
            return
        if event.type is EventType.APPROVAL_REQUESTED:
            self._close()
            return
        if event.type in self._SHOWN:
            self._close()
            line = render(event)
            if line is not None:
                print(line, file=self._err)

    def _write(self, text: str) -> None:
        if not text:
            return
        if not self._open:
            self._out.write(ANSWER_TAG)
            self._open = True
            self._new_line = False
        self._text += text
        # Piece by piece, and a piece may end anywhere: the gutter of a
        # line is written with the line's first character, whichever piece
        # brings it.
        for index, part in enumerate(terminal_safe(text, keep="\n\t").split("\n")):
            if index:
                self._out.write("\n")
                self._new_line = True
            if part:
                if self._new_line:
                    self._out.write(ANSWER_GUTTER)
                    self._new_line = False
                self._out.write(part)
        self._out.flush()

    def _close(self) -> None:
        if self._open:
            print(file=self._out)
            self._open = False
            self._new_line = False

    def shown(self, execution: Execution) -> None:
        """Print the outcome, unless the answer is already on the screen."""
        streamed = self._open and self._text.strip() == (execution.result or "").strip()
        self._close()
        if execution.succeeded:
            if not streamed:
                print(f"{ANSWER_TAG}{guttered(execution.result or '')}", file=self._out)
            return
        print(
            terminal_safe(
                f"[CHAT] This turn ended as {execution.state.value} "
                f"({execution.error_code}: {execution.error_message}). Nothing of it was stored."
            ),
            file=self._err,
        )


def guttered(text: str) -> str:
    """A model's text as an answer is printed: made safe for a terminal,
    and every line after the first behind :data:`ANSWER_GUTTER`."""
    first, *rest = terminal_safe(text, keep="\n\t").split("\n")
    return "\n".join([first, *(f"{ANSWER_GUTTER}{line}" if line else "" for line in rest)])


class TurnApprover:
    """The approver of one turn: the conversation's, and a memory of what
    was declined in this turn.

    A model that is told "a human declined this tool call" may simply ask
    again, and a person asked the same thing five times says yes to be rid
    of it. After :data:`MAX_DECLINES_PER_TOOL` no for a tool in one turn,
    a further call of that tool is declined without a question, and the
    person is told so in one line (ADR-0024, decision 106).
    """

    def __init__(self, inner: Approver, say: Callable[[str], None]) -> None:
        self._inner = inner
        self._say = say
        self._declined: dict[str, int] = {}

    async def request(self, request: ApprovalRequest) -> ApprovalResponse:
        name = request.tool_name
        if self._declined.get(name, 0) >= MAX_DECLINES_PER_TOOL:
            self._say(
                f"[APPROVAL] The model asked for {name} again. You already said no to it "
                "for this message: declined without asking."
            )
            return ApprovalResponse(approved=False, method="declined_this_turn")
        answer = await self._inner.request(request)
        if isinstance(answer, bool):
            answer = ApprovalResponse(approved=answer)
        if not answer.approved:
            self._declined[name] = self._declined.get(name, 0) + 1
        return answer


def message_anchor(item: StoredMessage) -> str:
    """What identifies one stored message of a session: a digest of its
    position, the run that wrote it and when. No text of it. Two sessions
    of one name (one deleted, one begun later) and a session before and
    after a rewind have different messages at a position, and so different
    anchors (ADR-0024, decision 95)."""
    identity = f"{item.position}\n{item.execution_id}\n{item.created_at.isoformat()}"
    return hashlib.sha256(identity.encode()).hexdigest()


@dataclass
class _Totals:
    turns: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost: Decimal = Decimal(0)
    unknown: int = 0
    currency: str = ""


@dataclass(frozen=True)
class _Request:
    """What one turn sent besides the recent turns: for ``/why``."""

    fitted: Fitted
    knowledge: tuple[RetrievedChunk, ...] = ()
    ranks: tuple[tuple[str, int | None, int | None], ...] = ()


class Conversation:
    """One open conversation: its stores, and what a turn is made of."""

    def __init__(
        self,
        *,
        settings: Settings,
        parts: RunParts,
        session_id: str,
        sessions: SessionStore | EphemeralSessions,
        stored_sessions: SessionStore | None = None,
        store: SQLiteAssistantStore,
        save: bool,
        memory: bool,
        tools: bool,
        denied: Sequence[str],
        stream: bool,
        approver: Approver,
        stop_check: Callable[[], str | None],
        sources: Sequence[Source],
        embedder: Embedder | None,
        local_only: bool,
        out: TextIO,
        err: TextIO,
    ) -> None:
        self.settings = settings
        self.parts = parts
        self.session_id = session_id
        self.sessions = sessions
        # The session as it is stored: what summaries and recalled pieces
        # were made of. The same store, except in a --no-save conversation.
        self.stored_sessions: SessionStore | EphemeralSessions = stored_sessions or sessions
        self.store = store
        self.save = save
        self.memory = memory
        self.tools = tools
        self.denied = frozenset(denied)
        self.stream = stream
        self.approver = approver
        self.stop_check = stop_check
        self.sources = sources
        self.embedder = embedder
        self.local_only = local_only
        self.out = out
        self.err = err
        self.scope = settings.scope()
        self.caps: LayerCaps = caps_for(settings.chat_context_chars)
        self.totals = _Totals()
        self.last: _Request | None = None
        self._new_facts: list[str] = []
        self._summary_failed = False
        self._stale = False
        self._degraded_said = False

    # ---------------------------------------------------------------- helpers
    def say(self, text: str) -> None:
        print(terminal_safe(text, keep="\n"), file=self.err)

    def _clean(self) -> Callable[[str], str]:
        return redactor(self.parts.stored_text_secrets())

    def _path(self) -> Path:
        return self.settings.database_path()

    # ---------------------------------------------------------------- start
    def inventory(self) -> Inventory:
        return self.store.inventory(self.scope, self.session_id)

    def banner(self) -> None:
        provider = self.parts.provider.name
        where = (
            "on this machine"
            if locality.on_this_machine(self.settings, provider)
            else "NOT on this machine: every turn is sent to it"
        )
        saving = (
            f"turns are stored in {self._path()}"
            if self.save
            else "--no-save: no turn, summary or recall of this conversation is stored. A "
            "fact or a hand-off you say yes to still is"
        )
        self.say(f"[CHAT] Conversation {self.session_id} for {self.scope}: {saving}.")
        self.say(
            f"[CHAT] Model: {provider}/{self.parts.model}, {where}. One turn sends at most "
            f"{self.caps.total} characters."
        )
        if self.local_only:
            self.say("[CHAT] This workspace is marked local-only: nothing leaves this machine.")
        if not self.memory:
            self.say("[MEMORY] --no-memory: only the recent turns that fit are sent.")
        else:
            self.say(f"[MEMORY] {self.inventory_line()}")
        if self.stream and not isinstance(self.parts.provider, StreamingModelProvider):
            self.say(f"[CHAT] Provider {provider} can't stream: answers arrive whole.")
        if self.denied:
            known = set(self.parts.registry.names()) | (CHAT_TOOLS if self.tools else set())
            self.say(
                "[CHAT] --deny-tool: not in this conversation: "
                + ", ".join(
                    name if name in known else f"{name} (no tool of that name here)"
                    for name in sorted(self.denied)
                )
                + "."
            )
        names = self._tool_names()
        if names:
            targets = self._targets()
            listed = ", ".join(
                f"{name} (simulated)" if target.external else name
                for name, target in sorted(targets.items())
            )
            self.say(
                f"[CHAT] Tools that ask you every time: {', '.join(sorted(names))}. "
                f"hand_off may hand work to: {listed or 'nobody (`vanthor chat allow AGENT`)'}."
            )
            if HAND_OFF_TOOL in names:
                for name, tools in sorted(self._kept_from().items()):
                    self.say(
                        f"[CHAT] Not to {name}: it has {', '.join(tools)}, which --deny-tool "
                        "takes out of this conversation."
                    )
        self.say("[CHAT] Type a line. /help lists the commands. Ctrl-D ends.")

    def inventory_line(self) -> str:
        found = self.inventory()
        covering = (
            f" covering {found.covers_from:%Y-%m-%d} to {found.covers_to:%Y-%m-%d}"
            if found.covers_from is not None and found.covers_to is not None
            else ""
        )
        how = (
            f"by words and by meaning ({self.embedder.model})"
            if self.embedder is not None
            else "by words only"
        )
        return (
            f"{found.pinned} pinned note(s), {found.facts} fact(s), {found.summaries} "
            f"summary(ies){covering}, {found.pieces} piece(s) of older turns searchable {how}"
        )

    def _mark_is_stale(self) -> bool:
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
        stored = self.stored_sessions.load_messages(self.scope, self.session_id)
        last = next((item for item in stored if item.position == through - 1), None)
        if last is None:
            return True
        # A mark without an anchor was written before anchors existed: it
        # is held to the count alone, which is what there is.
        return bool(anchor) and message_anchor(last) != anchor

    def check_stale(self) -> None:
        """Summaries of turns that are not in the session any more (it was
        deleted or rewound with ``vanthor sessions``) describe a
        conversation that no longer exists: they are not sent, and nothing
        is summarised on top of them. It stays so until a person removes
        them: the harness never decides by itself that a memory is to be
        thrown away."""
        if not self.memory or not self._mark_is_stale():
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

    # ---------------------------------------------------------------- tools
    def _tool_names(self) -> set[str]:
        if not self.tools:
            return set()
        names = set(CHAT_TOOLS) - self.denied
        if not self.memory:
            names.discard(REMEMBER_TOOL)
        # A plugin's tool of the same name is the plugin's: no chat tool
        # is built beside it.
        return {name for name in names if self.parts.registry.get(name) is None}

    def _targets(self) -> dict[str, HandOffTarget]:
        targets: dict[str, HandOffTarget] = {}
        path = self._path()
        agents = read_store(path) if has_agent_tables(path) else None
        for target in self.store.list_targets(self.scope):
            if target.kind == "external":
                if self.local_only:
                    continue  # a real one would send the objective off this machine
                targets[target.name] = HandOffTarget(
                    target.name, external=True, role=EXTERNAL_ROLES.get(target.name, "")
                )
                continue
            agent = None if agents is None else agents.get_agent(self.scope, target.name)
            if agent is None or agent.status != "enabled":
                continue
            if not self._has_denied(agent):
                targets[target.name] = HandOffTarget(target.name, role=agent.config.description)
        return targets

    def _has_denied(self, agent: AgentRecord) -> list[str]:
        """The tools of ``agent`` that this conversation denies. Work is not
        handed to an agent that has one: its task would run with the tool a
        person took away here (ADR-0033, section 6)."""
        return sorted(self.denied & set(agent.config.tools))

    def _kept_from(self) -> dict[str, list[str]]:
        """The agents on the list that are kept off it for that, and why."""
        path = self._path()
        agents = read_store(path) if has_agent_tables(path) else None
        if agents is None or not self.denied:
            return {}
        found = {
            target.name: agents.get_agent(self.scope, target.name)
            for target in self.store.list_targets(self.scope)
            if target.kind == "agent"
        }
        return {
            name: tools
            for name, agent in found.items()
            if agent is not None and agent.status == "enabled"
            if (tools := self._has_denied(agent))
        }

    def _enqueue(self, agent: str, objective: str) -> Queued:
        """Queue one ordinary task for ``agent``, after a person's yes.
        Everything is read again now: the list, and the agent.

        Two writes, in two stores: the task, then the row that ties it to
        this conversation. They fail apart. When the first fails nothing
        was handed off. When only the second fails a task *is* queued, and
        saying "nothing was handed off" would be false and would invite a
        second one: the person and the model are told the task's ID and
        that its answer will not come back here (decision 97)."""
        scope, actor = self.scope, security.actor()
        if all(t.name != agent or t.kind != "agent" for t in self.store.list_targets(scope)):
            raise HandOffRefused(f"nothing was handed off: {agent} is no longer allowed")
        try:
            queue = open_store(self._path())
            found = queue.get_agent(scope, agent)
            if found is None or found.status != "enabled":
                raise HandOffRefused(
                    f"nothing was handed off: agent {agent} is gone or switched off"
                )
            if denied := self._has_denied(found):
                raise HandOffRefused(
                    f"nothing was handed off: agent {agent} has {', '.join(denied)}, which "
                    "this conversation was started without (--deny-tool)"
                )
            task = queue.enqueue(scope, agent, objective, actor=actor)
        except StorageError as exc:
            raise HandOffRefused(f"nothing was handed off: {exc.message}") from exc
        try:
            self.store.record_handoff(
                scope,
                self.session_id,
                agent=agent,
                task_id=task.id,
                objective=objective,
                actor=actor,
            )
        except StorageError as exc:
            self.say(
                f"[HANDOFF] Queued as {task.id} for {agent}, but not tied to this "
                f"conversation ({exc.message}): its answer will not be reported here. "
                f"`vanthor agents task {task.id}` shows it, `vanthor agents cancel "
                f"{task.id}` takes it out of the queue."
            )
            return Queued(task.id, tied=False)
        return Queued(task.id)

    def _record_dispatch(self, request: DispatchRequest, note: str) -> str:
        # After the person's yes, everything is read again, as for an agent
        # of the queue: the list, and the mark that keeps a workspace's
        # content on this machine. A question can stay on the screen for
        # minutes, and `chat disallow` may have been typed meanwhile.
        if all(
            target.name != request.kind or target.kind != "external"
            for target in self.store.list_targets(self.scope)
        ):
            raise HandOffRefused(f"nothing was handed off: {request.kind} is no longer allowed")
        if locality.is_local_only(self.settings):
            raise HandOffRefused(
                "nothing was handed off: this workspace is marked local-only, and an "
                "external agent is not on this machine"
            )
        recorded = self.store.record_dispatch(
            self.scope,
            self.session_id,
            kind=request.kind,
            objective=request.objective,
            acknowledgement=note,
            actor=security.actor(),
        ).id
        # The harness's own words, whatever the model goes on to say of it.
        self.say(
            f"[SIMULATED] Recorded a request for {request.kind} as {recorded}. "
            "No agent was started and nothing was sent anywhere."
        )
        return recorded

    def _store_fact(self, text: str) -> str:
        fact = self.store.add_fact(self.scope, text, origin="model", actor=security.actor())
        self._new_facts.append(fact.id)
        return fact.id

    def _open_handoffs(self) -> list[tuple[Handoff, str]]:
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

    def _registry(self) -> tuple[ToolRegistry, frozenset[str]]:
        registry = ToolRegistry()
        if not self.tools:
            return registry, frozenset()
        for name in self.parts.registry.names():
            tool = self.parts.registry.get(name)
            # --deny-tool takes any tool out of the turn: the model is not
            # shown it, and the policy denies it too (decision 96).
            if tool is not None and name not in self.denied:
                registry.register(tool)
        built = self._own_tools()
        for tool in built:
            registry.register(tool)
        return registry, frozenset(tool.name for tool in built)

    def _own_tools(self) -> tuple[Tool, ...]:
        """The assistant's own tools, as this turn may have them."""
        names = self._tool_names()
        built: list[Tool] = []
        if REMEMBER_TOOL in names:
            built.append(remember_tool(self._store_fact, clean=self._clean()))
        if HAND_OFF_TOOL in names:
            targets = self._targets()
            if targets:
                built.append(
                    hand_off_tool(
                        targets,
                        enqueue=self._enqueue,
                        bridges=simulated_bridges(self._record_dispatch),
                        open_count=lambda: sum(
                            1
                            for _handoff, status in self._open_handoffs()
                            if status in {"queued", "running"}
                        ),
                        clean=self._clean(),
                    )
                )
        return tuple(built)

    # ---------------------------------------------------------------- layers
    def _reports(self, *, announce: bool) -> tuple[tuple[DelegatedResult, ...], dict[str, str]]:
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
        for handoff, status in reversed(self._open_handoffs()):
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
        return prepared(results, self._clean()), owners

    def _status(self) -> tuple[str, ...]:
        lines: list[str] = []
        for handoff, status in self._open_handoffs():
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

    def layers(
        self, line: str | None, *, announce: bool
    ) -> tuple[ChatLayers, dict[str, str], tuple[tuple[str, int | None, int | None], ...]]:
        """The layers for a turn that sends ``line`` (None: no line is
        known yet, so nothing is retrieved)."""
        if not self.memory:
            return ChatLayers(), {}, ()
        reports, owners = self._reports(announce=announce)
        clean = self._clean()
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
                MemoryItem("summary", item.id, _covers(item), clean(item.text))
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
        return (
            ChatLayers(pinned, summaries, tuple(retrieved), reports, self._status()),
            owners,
            tuple(ranks),
        )

    # ---------------------------------------------------------------- a turn
    def limits(self) -> ExecutionLimits:
        limits = self.settings.limits()
        return limits.model_copy(
            update={"timeout_seconds": max(limits.timeout_seconds, MIN_TURN_SECONDS)}
        )

    def turn(self, line: str) -> Execution:
        layers, owners, ranks = self.layers(line, announce=True)
        fitted = fit_layers(layers, self.caps)
        scope = self.scope
        sink = ChatSink(self.out, self.err, live=self.stream)
        approver = TurnApprover(self.approver, self.say)
        token = CancellationToken()
        if turns.TURN_SERVICE:
            asked = Turn(
                scope=scope,
                text=line,
                agent_id="assistant",
                session_id=self.session_id,
                session_revision=None,
                keep=Keep.STORED if self.save else Keep.IN_MEMORY,
                tools=self.tools,
                denied_tools=self.denied,
                memory=self.memory,
                stream=self.stream,
                limits=self.limits(),
                context=ConversationContext(
                    layers=fitted.layers,
                    caps=self.caps,
                    max_messages=self.settings.max_context_messages,
                    max_output_tokens=self.settings.max_output_tokens,
                ),
                cancel=token,
            )
            parts = TurnParts(
                provider=self.parts.provider,
                model=self.parts.model,
                prices=self.parts.prices,
                registry=self.parts.registry,
                own_tools=self._own_tools() if self.tools else (),
                policy=self.parts.policy,
                person=True,
                approver=approver,
                audit=self.parts.audit,
                audit_key=self.parts.audit_key,
                sessions=self.sessions if self.save else None,
                in_memory_sessions=None if self.save else self.sessions,
                knowledge=self.parts.knowledge,
                spending=self.parts.spending,
                stop_check=self.stop_check,
                secrets=self.parts.broker,
                clean=self._clean(),
                effects=None,
                events=EventBus([sink]),
            )
            with handling_interrupts(InterruptHandler(token, self.err, announce=True)):
                execution = run_turn_sync(asked, parts).execution
        else:
            execution = self._old_turn(line, fitted, sink, approver, token)
        sink.shown(execution)
        self._count(execution)
        self.last = _Request(fitted, tuple(execution.knowledge), ranks)
        if execution.succeeded:
            # Once per task: an answer that was in front of a turn that
            # completed is not put there again.
            for result in fitted.layers.reports:
                owner = owners.get(result.task_id)
                if owner is not None:
                    self.store.mark_reported(scope, owner)
        return execution

    def _old_turn(
        self,
        line: str,
        fitted: Fitted,
        sink: ChatSink,
        approver: Approver,
        token: CancellationToken,
    ) -> Execution:
        """The wiring before ADR-0032. Goes in item A6 (``cli/turns.py``)."""
        registry, built = self._registry()
        scope = self.scope
        policy = ExecutionPolicy(
            workspace=self.parts.policy,
            user_id=scope.user_id,
            workspace_id=scope.workspace_id,
            agent_tools=None,
            tools=self.tools,
            denied_tools=self.denied,
            own_tools=built,
            person=True,
        )
        runtime = AgentRuntime(
            provider=self.parts.provider,
            registry=registry,
            policy=policy,
            approver=approver,
            audit=self.parts.audit,
            audit_key=self.parts.audit_key,
            model=self.parts.model,
            limits=self.limits(),
            events=EventBus([sink]),
            prices=self.parts.prices,
            stream=self.stream,
            context=ChatContextBuilder(
                layers=fitted.layers,
                caps=self.caps,
                max_messages=self.settings.max_context_messages,
                # The instructions name the tools this turn offers, and
                # only those (review finding R9).
                system_prompt=chat_system_prompt(registry.names()),
                max_output_tokens=self.settings.max_output_tokens,
            ),
            sessions=self.sessions,
            knowledge=self.parts.knowledge if self.memory else None,
            spending=self.parts.spending,
            stop_check=self.stop_check,
            secrets=self.parts.broker,
            clean_context=self._clean(),
        )
        with handling_interrupts(InterruptHandler(token, self.err, announce=True)):
            return runtime.run_sync(
                line,
                agent_id="assistant",
                session_id=self.session_id,
                user_id=scope.user_id,
                workspace_id=scope.workspace_id,
                cancel=token,
            )

    def _count(self, execution: Execution) -> None:
        totals = self.totals
        totals.turns += 1
        totals.input_tokens += execution.usage.input_tokens
        totals.output_tokens += execution.usage.output_tokens
        if execution.cost.total is None:
            totals.unknown += 1
        else:
            totals.cost += execution.cost.total
        totals.currency = execution.cost.currency or totals.currency

    # ---------------------------------------------------------------- after a turn
    def after_turn(self) -> None:
        """What is owed after an answer was shown and before the next
        prompt: the embeddings of new facts, and a summary of the turns
        that no longer fit, when there are enough of them."""
        self._embed_facts()
        if not (self.memory and self.save) or self._stale or self._summary_failed:
            return
        if self._mark_is_stale():
            # Another command rewound or deleted the session while this
            # conversation was open.
            self.check_stale()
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

    def _embed_facts(self) -> None:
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
                text=self._clean()(text),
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
        self._count(execution)
        self.totals.turns -= 1
        if not execution.succeeded:
            raise StorageError(f"the summarising call ended as {execution.state.value}")
        # Cleaned of known secrets first, cut second.
        return self._clean()(execution.result or "").strip()[:MAX_SUMMARY_CHARS]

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
        through = self.store.summarised_through(self.scope, self.session_id)
        turns = _turns([item for item in out_of_view if item.position >= through])
        waiting = sum(len(turn.text) for turn in turns)
        if not turns or waiting < max(room // 4, 1_000):
            return
        taken: list[_Turn] = []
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

    # ---------------------------------------------------------------- commands
    def command(self, line: str, *, pasted: bool = False, stdin: TextIO | None = None) -> bool:
        """Carry out a ``/`` command. Returns False to leave. ``pasted``:
        the line did not arrive alone (other input was waiting with it), so
        it may not be a line the person typed as a command."""
        word, _, rest = line.partition(" ")
        rest = rest.strip()
        if word in {"/quit", "/exit"}:
            return False
        if word == "/help":
            print(HELP, file=self.err)
        elif word == "/context":
            layers, _owners, ranks = self.layers(rest or None, announce=False)
            self._show_request(_Request(fit_layers(layers, self.caps), (), ranks), rest or None)
        elif word == "/why":
            if self.last is None:
                self.say("[CHAT] No turn was sent yet in this conversation.")
            else:
                self._show_request(self.last, "")
        elif word == "/remember":
            self._remember(rest, pasted=pasted, stdin=stdin)
        elif word == "/memory":
            self.say(f"[MEMORY] {self.inventory_line()}")
            self.say("[MEMORY] `vanthor memory list` shows each, `vanthor memory forget` deletes.")
        elif word == "/forget":
            self._forget_last(rest)
        elif word == "/tasks":
            self._tasks()
        elif word == "/cost":
            self._cost()
        else:
            self.say(f"[CHAT] {word} is not a command. /help lists them. Nothing was sent.")
        return True

    def _show_request(self, request: _Request, line: str | None) -> None:
        caps = self.caps
        self.say(f"[CONTEXT] One turn sends at most {caps.total} characters, in layers:")
        ranks = {ref: (lexical, semantic) for ref, lexical, semantic in request.ranks}
        used = 0
        for use in request.fitted.uses:
            used += use.chars
            left = f", {use.left_out} left out (over the cap)" if use.left_out else ""
            cap = caps.retrieved // 2 if use.name.startswith("retrieved") else use.cap
            self.say(f"  {use.name}: {use.chars} of {cap} characters{left}")
            for ref, label, size in use.pieces:
                why = ""
                if ref in ranks:
                    lexical, semantic = ranks[ref]
                    why = f"  [by words: {lexical or '-'}, by meaning: {semantic or '-'}]"
                detail = f" ({size} chars)" if size else ""
                self.say(f"    {ref}  {label}{detail}{why}")
        if line is None:
            self.say("  (nothing was retrieved: /context LINE shows what LINE would bring back)")
        if request.knowledge:
            self.say(
                f"  project knowledge: {len(request.knowledge)} excerpt(s), at most "
                f"{caps.retrieved // 2} characters"
            )
            for chunk in request.knowledge:
                self.say(f"    {chunk.ref}  {chunk.title}")
        elif self.memory and (line is None or line):
            self.say(
                f"  project knowledge: looked up for the line when it is sent, at most "
                f"{caps.retrieved // 2} characters"
            )
        self.say(
            f"  recent turns: the latest whole turns that fit in what is left "
            f"(at least {max(caps.total - used - caps.retrieved // 2, 0)} characters)"
        )

    def _remember(self, text: str, *, pasted: bool = False, stdin: TextIO | None = None) -> None:
        """``/remember`` stores without a question because a person typed
        it: the line is the approval. A line that came in with other input
        (a paste of several lines, text typed ahead while a turn ran) was
        perhaps never read as a command by anyone, so it is shown and asked
        about like a model's ``remember`` (decision 106)."""
        if not text:
            self.say("[MEMORY] /remember TEXT stores TEXT. Nothing was stored.")
            return
        if len(text) > MAX_FACT_CHARS or not as_shown(text):
            self.say(
                f"[MEMORY] Nothing was stored: a fact is one line of at most {MAX_FACT_CHARS} "
                "plain characters."
            )
            return
        if pasted:
            self.say(
                "[MEMORY] This /remember arrived together with other input, as a paste "
                "does. It would store this as a fact:"
            )
            self.say(f"  | {text}")
            if stdin is None:
                self.say("[MEMORY] Nothing was stored: type the command on a line of its own.")
                return
            # A yes counts only if it was typed after the question: the
            # rest of what came in with the line is thrown away.
            discard_pending_input(stdin)
            print("[MEMORY] Store it? [y/N] ", end="", file=self.err, flush=True)
            try:
                answer = stdin.readline()
            except (OSError, ValueError):
                answer = ""
            if not is_yes(answer):
                self.say("[MEMORY] Nothing was stored.")
                return
        fact = self.store.add_fact(self.scope, text, origin="person", actor=security.actor())
        self._new_facts.append(fact.id)
        self._embed_facts()
        self.say(f"[MEMORY] Stored as {fact.id}. `vanthor memory pin {fact.id}` sends it always.")

    def _forget_last(self, rest: str) -> None:
        if rest != "last":
            self.say("[CHAT] /forget last removes the last turn. Nothing was removed.")
            return
        stored = self.sessions.load_messages(self.scope, self.session_id)
        starts = [item.position for item in stored if item.message.role is Role.USER]
        if not starts:
            self.say("[CHAT] There is no turn to remove.")
            return
        if starts[-1] < self.store.summarised_through(self.scope, self.session_id):
            self.say(
                "[CHAT] The last turn is already part of a summary. `vanthor memory forget "
                f"--session {self.session_id}` removes the conversation and what was made of it."
            )
            return
        removed = self.sessions.rewind_session(self.scope, self.session_id, turns=1)
        self.say(
            f"[CHAT] Removed the last turn ({removed} message(s)). What the model's host "
            "already received can't be taken back."
        )

    def _tasks(self) -> None:
        handoffs = self.store.list_handoffs(self.scope, self.session_id)
        if not handoffs:
            self.say("[HANDOFF] This conversation handed nothing off.")
            return
        open_now = {handoff.id: status for handoff, status in self._open_handoffs()}
        for handoff in handoffs:
            if handoff.kind == "external":
                state = "SIMULATED: recorded only, nothing ran"
                ref = handoff.id
            else:
                state = open_now.get(handoff.id, "reported")
                ref = handoff.task_id
            objective = " ".join(handoff.objective.split())
            if len(objective) > 80:
                objective = objective[:77] + "..."
            self.say(
                f"[HANDOFF] {ref}  {handoff.target}  {state}  "
                f"{handoff.created_at:%Y-%m-%d %H:%M} UTC  {objective}"
            )

    def _cost(self) -> None:
        totals = self.totals
        if totals.unknown:
            cost = (
                f"unknown for {totals.unknown} call(s): no price for the model in "
                "VANTHOR_PRICE_TABLE"
            )
        else:
            cost = f"{format_money(totals.cost)} {totals.currency}".strip()
        self.say(
            f"[COST] {totals.turns} turn(s), {totals.input_tokens} input and "
            f"{totals.output_tokens} output tokens, cost {cost}. `vanthor usage --by route` "
            "has the ledger."
        )


def _covers(summary: Summary) -> str:
    vague = "" if summary.level == 1 else f", summarised {summary.level} times"
    return (
        f"summary of turns from {summary.covers_from:%Y-%m-%d} to "
        f"{summary.covers_to:%Y-%m-%d}{vague}"
    )


@dataclass(frozen=True)
class _Turn:
    """One turn of a session on its way into memory. ``text`` is the turn
    as the summarising model is shown it, with a label the harness wrote in
    front of what each side said. ``said`` is what each side said, word for
    word, for the recalled pieces."""

    first: StoredMessage
    last: StoredMessage
    text: str
    said: tuple[tuple[PieceRole, str], ...]


def _turns(stored: Sequence[StoredMessage]) -> list[_Turn]:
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
    found: list[_Turn] = []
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
            found.append(_Turn(turn[0], turn[-1], "\n".join(lines), tuple(said)))
    return found


def _converse(
    args: argparse.Namespace,
    settings: Settings,
    out: TextIO,
    err: TextIO,
    stdin: TextIO,
    *,
    open_parts: OpenParts,
    stop_reason: Callable[[], str | None],
    sources: Sequence[Source],
    provider: ModelProvider | None,
    approver: Approver | None,
) -> int:
    if not MIN_TOTAL_CHARS <= settings.chat_context_chars <= MAX_TOTAL_CHARS:
        raise ConfigurationError(f"--context-chars must be {MIN_TOTAL_CHARS} to {MAX_TOTAL_CHARS}")
    session_id = f"chat-{uuid.uuid4().hex[:8]}" if args.new else (args.session or DEFAULT_SESSION)
    if re.fullmatch(IDENTIFIER_PATTERN, session_id) is None:
        raise ConfigurationError(
            "--session must be 1 to 64 letters, digits, dots, dashes or underscores, and "
            "start with a letter or a digit"
        )
    stopped = stop_reason()
    if stopped is not None:
        print(terminal_safe(f"error: not started: {stopped}"), file=err)
        return EXIT_FAILED
    # The local-only mark, before a provider is built or anything is sent.
    local_only = locality.is_local_only(settings)
    refused = "" if provider is not None else locality.provider_refusal(settings)
    if refused:
        print(terminal_safe(f"error: not started: {refused}"), file=err)
        return EXIT_FAILED
    memory = not args.no_memory
    embedder = build_embedder(settings) if memory else None
    parts = open_parts(settings, err, provider=provider, memory=memory, tools=not args.no_tools)
    store = open_assistant(settings)
    save = not args.no_save
    clean = redactor(parts.stored_text_secrets())
    stored_sessions = sessions_cli.open_store(settings.database_path(), clean=clean)
    sessions: SessionStore | EphemeralSessions = (
        stored_sessions if save else EphemeralSessions(clean)
    )
    # One reader for the prompt and for a question inside a turn, so that a
    # question left unanswered does not swallow the next line.
    typed = SharedInput(stdin)
    conversation = Conversation(
        settings=settings,
        parts=parts,
        session_id=session_id,
        sessions=sessions,
        stored_sessions=stored_sessions,
        store=store,
        save=save,
        memory=memory,
        tools=not args.no_tools,
        denied=args.deny_tool,
        stream=not args.no_stream,
        approver=approver or ConsoleApprover(stdin=typed, err=err),  # type: ignore[arg-type]
        stop_check=stop_reason,
        sources=sources,
        embedder=embedder,
        local_only=local_only,
        out=out,
        err=err,
    )
    conversation.banner()
    conversation.check_stale()
    interactive = is_interactive(stdin, err)
    failed = False
    while True:
        # Input that is already there before the prompt is shown was typed
        # ahead or pasted: nobody answered this prompt with it.
        ahead = interactive and input_waiting(stdin)
        if interactive:
            print("you> ", end="", file=err, flush=True)
        raw = typed.readline()
        if raw == "":
            break
        pasted = ahead or (interactive and input_waiting(stdin))
        line = raw.strip()
        if not line:
            if not memory:
                continue
            # An empty line is enough to hear about handed-off work.
            reports, _owners = conversation._reports(announce=True)
            if reports:
                conversation.say("[HANDOFF] Your next line shows the assistant these answers.")
            continue
        if clean(line) != line:
            conversation.say("[CHAT] Input contains a known credential. Remove it and retry.")
            failed = True
            continue
        if line.startswith("/"):
            if not conversation.command(
                line,
                pasted=pasted,
                stdin=typed,  # type: ignore[arg-type]
            ):
                break
            continue
        execution = conversation.turn(line)
        if typed.unanswered:
            # The turn ended while a question was still on the screen (it
            # timed out or was cancelled). Its answer is not waited for any
            # more, and what is typed now is not lost: it is the next line.
            conversation.say(
                "[CHAT] The question above was not answered before the turn ended, and it "
                "is closed: nothing was approved. What you type now is a new line to the "
                "assistant, not an answer to it."
            )
        failed = not execution.succeeded
        if execution.error_code == "session_conflict":
            conversation.say(
                "[CHAT] Another `vanthor chat` wrote to this conversation. Leave one of them."
            )
        if execution.succeeded:
            conversation.after_turn()
    if save:
        conversation.say(
            f"[CHAT] Left. The conversation is stored as {session_id}: `vanthor chat"
            + ("" if session_id == DEFAULT_SESSION else f" --session {session_id}")
            + "` continues it."
        )
    return EXIT_FAILED if failed and not interactive else EXIT_OK


__all__ = ["Conversation", "add_parser", "open_assistant", "read_assistant", "run"]
