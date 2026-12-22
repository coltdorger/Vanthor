"""The two ways a case is asked, and what each leaves behind.

:func:`ask_cli` is the product: ``vanthor.cli.main.main`` with a command
line, typed input, a database in a temporary directory, and a real signal.
Only the model is a mock.

:func:`ask_in_memory` runs the same turns with no command line, no file and
no database: the runtime, handed small stores that live in this process. It
is what a second interface has to come to, built by hand. It is written
without a line of ``vanthor.cli``, which is the point: Phase 2 (item A2)
moves the building of a turn out of the command line, and then its service
takes the place of the hand-built part here and has to come to the same.

Both return a :class:`Recording`. ``behavior`` is what the two must agree
on. ``interface`` is what only a command has: its output, its exit code and
its files.
"""

from __future__ import annotations

import io
import json
import signal
import sqlite3
import uuid
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from tests.parity.cases import CREDENTIAL, Case
from tests.parity.recorder import (
    CTRL_C,
    STOP_FILE,
    Normalizer,
    Recorder,
    WatchedModel,
)
from tests.plugin_helpers import Tty
from vanthor.agents.assistant import remember_tool
from vanthor.cli import main as main_cli
from vanthor.config.settings import Settings
from vanthor.context.assistant import (
    ChatContextBuilder,
    ChatLayers,
    MemoryItem,
    chat_system_prompt,
    fit_layers,
)
from vanthor.context.builder import ContextBuilder
from vanthor.core.errors import StorageError
from vanthor.core.messages import Message
from vanthor.gateway.accounting import format_money
from vanthor.gateway.factory import DEFAULT_MOCK_MODEL
from vanthor.memory.assistant import caps_for
from vanthor.memory.audit import (
    GENESIS_HASH,
    AuditEntry,
    AuditRecord,
    ChainStatus,
    arguments_digest,
)
from vanthor.memory.knowledge import Chunk, ChunkHit, ChunkVector, DocumentRecord, content_hash
from vanthor.memory.redaction import clean_message
from vanthor.memory.retrieval import KnowledgeRetriever
from vanthor.memory.sqlite import SQLiteSessionStore
from vanthor.memory.sqlite_assistant import SQLiteAssistantStore
from vanthor.memory.sqlite_security import SQLiteSecurityStore
from vanthor.memory.store import LoadedSession, Scope, SessionRecord, StoredMessage
from vanthor.memory.usage import Reservation, RunRecord, RunUsage
from vanthor.observability.events import EventBus
from vanthor.runtime.agent import AgentRuntime
from vanthor.runtime.execution import CancellationToken
from vanthor.security.assistant import AssistantPolicy
from vanthor.security.policy import ApprovalRequest, ApprovalResponse
from vanthor.security.secrets import redactor
from vanthor.security.workspace import WorkspacePermissionPolicy, WorkspacePolicy
from vanthor.tools.builtin import builtin_registry
from vanthor.tools.registry import ToolRegistry

# Both adapters are handed this key, so a digest of a call's arguments is
# the same text in both, and is compared instead of being blanked.
AUDIT_KEY = bytes(range(32))
AUDIT_FAILURE = "the audit log could not be written (a test made it fail)"
STOP_FILE_NAME = "STOP"
# A turn of a conversation may take at least this long, whatever the setting.
CHAT_TURN_SECONDS = 300.0
# The account the test names, as the command records it.
ACTOR = "os:tester"
NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


@dataclass
class Recording:
    behavior: dict[str, Any]
    interface: dict[str, Any] | None = None


def prepare(case: Case, directory: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    """The environment both adapters read their settings from."""
    prices = directory / "prices.json"
    entries = [
        {
            "provider": "mock",
            "model": model,
            "input_per_million": "1000",
            "output_per_million": "3000",
        }
        for model in ("mock-arithmetic-1", "mock-scripted-1")
    ]
    prices.write_text(json.dumps({"currency": "USD", "prices": entries}), encoding="utf-8")
    monkeypatch.setenv("VANTHOR_DB_PATH", str(directory / "vanthor.db"))
    monkeypatch.setenv("VANTHOR_STOP_FILE", str(directory / STOP_FILE_NAME))
    monkeypatch.setenv("VANTHOR_PRICE_TABLE", str(prices))
    if case.recorded:
        monkeypatch.setenv("VANTHOR_RECORD_USAGE", "true")
        monkeypatch.setenv("VANTHOR_AUDIT", "true")
    for name, value in case.env.items():
        monkeypatch.setenv(name, value)
    return Settings.from_env()


# ==================================================================== the command
def ask_cli(case: Case, directory: Path, monkeypatch: pytest.MonkeyPatch) -> Recording:
    settings = prepare(case, directory, monkeypatch)
    database, stop = settings.database_path(), settings.stop_file_path()
    if case.recorded:
        database.with_name(database.name + ".audit-key").write_text(
            AUDIT_KEY.hex() + "\n", encoding="ascii"
        )
        database.with_name(database.name + ".audit-key").chmod(0o600)
    for name, text in case.knowledge:
        (directory / name).write_text(text, encoding="utf-8", newline="\n")
        assert _command(["knowledge", "add", str(directory / name)])[0] == 0
    for text in case.pinned:
        SQLiteAssistantStore(database, digest=_digest).add_fact(
            case.scope, text, origin="person", actor=ACTOR, pinned=True
        )
    if case.history:
        store = SQLiteSessionStore(database)
        for count, (execution_id, messages) in enumerate(_earlier(case)):
            store.append_messages(
                case.scope,
                _session(case),
                execution_id=execution_id,
                messages=messages,
                expected_count=2 * count,
                title=case.history[0][0],
            )
    if case.stopped:
        stop.touch()
    if case.audit_fails:
        monkeypatch.setattr(SQLiteSecurityStore, "append", _refuse_to_record)

    recorder = Recorder()
    recorder.watch(monkeypatch)
    model = WatchedModel(
        case.model(),
        recorder,
        during=case.during,
        happens={
            CTRL_C: lambda: signal.raise_signal(signal.SIGINT),
            STOP_FILE: stop.touch,
        },
    )
    monkeypatch.setattr(main_cli, "build_provider", lambda _config: model)
    answered = any(answers for _line, answers in case.lines)
    typed = "".join(f"{text}\n" for line, answers in case.lines for text in (line, *answers))
    code, out, err = (
        _command(_run_arguments(case))
        if case.command == "run"
        else _command(_chat_arguments(case), typed, terminal=answered)
    )

    normal = Normalizer(directory)
    stored = _tables(database)
    behavior = normal.value(
        {"turns": [turn.as_json() for turn in recorder.turns], "stored": _stored(stored)}
    )
    json_output = case.command == "run" and case.json and bool(out)
    interface = {
        "arguments": _run_arguments(case) if case.command == "run" else _chat_arguments(case),
        "typed": typed.splitlines() if case.command == "chat" else [],
        "exit_code": code,
        "stdout": json.loads(out) if json_output else out.splitlines(),
        "stderr": err.splitlines(),
        "audit_chain_ok": (
            SQLiteSecurityStore(database).verify(case.scope).ok if stored.get("audit_log") else None
        ),
        "rows": {name: len(rows) for name, rows in sorted(stored.items()) if rows},
        "files": sorted(
            path.name for path in directory.iterdir() if not path.name.endswith(("-wal", "-shm"))
        ),
    }
    return Recording(behavior, normal.value(interface))


def _session(case: Case) -> str:
    """The session a case continues: chat has one name for it."""
    return "assistant" if case.command == "chat" else "earlier"


def _earlier(case: Case) -> list[tuple[str, list[Message]]]:
    return [
        (f"exe_{number:016x}", [Message.user(said), Message.assistant(text=answered)])
        for number, (said, answered) in enumerate(case.history, start=1)
    ]


def _digest(text: str) -> str:
    return arguments_digest(AUDIT_KEY, text)


def _refuse_to_record(_store: object, _scope: Scope, _entry: AuditEntry) -> AuditRecord:
    raise StorageError(AUDIT_FAILURE)


def _command(
    arguments: list[str], typed: str = "", *, terminal: bool = False
) -> tuple[int, str, str]:
    out, err = io.StringIO(), Tty() if terminal else io.StringIO()
    stdin = Tty(typed) if terminal else io.StringIO(typed)
    code = main_cli.main(arguments, stdout=out, stderr=err, stdin=stdin)
    return code, out.getvalue(), err.getvalue()


def _run_arguments(case: Case) -> list[str]:
    ((line, _answers),) = case.lines
    return [
        "run",
        line,
        *(["--json"] if case.json else []),
        *(["--session", _session(case)] if case.history else ["--save"] if case.save else []),
        *([] if case.memory else ["--no-knowledge"]),
        *(f"--deny-tool={name}" for name in case.denied),
    ]


def _chat_arguments(case: Case) -> list[str]:
    return [
        "chat",
        *([] if case.save else ["--no-save"]),
        *([] if case.memory else ["--no-memory"]),
        *([] if case.tools else ["--no-tools"]),
        *(f"--deny-tool={name}" for name in case.denied),
    ]


def _tables(database: Path) -> dict[str, list[dict[str, Any]]]:
    """Every row of every table, without the full-text index's own tables."""
    if not database.exists():
        return {}
    with closing(sqlite3.connect(database)) as connection:
        connection.row_factory = sqlite3.Row
        names = [
            name
            for (name,) in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
            )
            if not name.startswith("sqlite_") and "fts" not in name
        ]
        return {
            name: [
                dict(row)
                for row in connection.execute(f"SELECT * FROM {name} ORDER BY rowid")  # noqa: S608
            ]
            for name in names
        }


_USAGE = (
    "execution_id",
    "status",
    "state",
    "currency",
    "cost",
    "known_cost",
    "charged",
    "model_calls",
    "input_tokens",
    "output_tokens",
)


def _stored(tables: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """What a turn left in the database, in the words ``_Stores`` uses."""
    written = {
        (row["user_id"], row["workspace_id"])
        for name in ("messages", "audit_log", "usage_runs", "assistant_facts")
        for row in tables.get(name, [])
    }
    return {
        "scopes": [list(scope) for scope in sorted(written)],
        "messages": [
            {
                "session": row["session_id"],
                "position": row["position"],
                "execution_id": row["execution_id"],
                "message": json.loads(row["content"]),
            }
            for row in tables.get("messages", [])
        ],
        "audit": [
            {
                "sequence": row["sequence"],
                "type": row["type"],
                "actor": row["actor"],
                "execution_id": row["execution_id"],
                "data": json.loads(row["data"]),
            }
            for row in tables.get("audit_log", [])
        ],
        "usage": [{name: row[name] for name in _USAGE} for row in tables.get("usage_runs", [])],
        "facts": [
            {"id": row["id"], "text": row["text"], "by": row["origin"], "pinned": row["pinned"]}
            for row in tables.get("assistant_facts", [])
        ],
    }


# ==================================================================== in memory
def _id(prefix: str) -> str:
    """An ID as long as a stored one: the mock counts characters as tokens."""
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class _Stores:
    """What a run may leave behind, in lists: a session store, an audit log,
    a usage ledger, the assistant's facts and a searchable set of notes."""

    def __init__(self, case: Case, clean: Callable[[str], str]) -> None:
        self._scope = case.scope
        self._clean = clean
        self._audit_fails = case.audit_fails
        self._written: set[tuple[str, str]] = set()
        self.messages: dict[str, list[StoredMessage]] = {}
        self.audit: list[AuditRecord] = []
        self.usage: dict[str, RunRecord] = {}
        self.facts: list[dict[str, Any]] = []
        for text in case.pinned:
            self._keep(text, by="person", pinned=1)
        for execution_id, messages in _earlier(case):
            self.append_messages(
                case.scope,
                _session(case),
                execution_id=execution_id,
                messages=messages,
                expected_count=len(self.messages.get(_session(case), ())),
                title="",
            )
        self.notes = [(_id("doc"), title, text) for title, text in case.knowledge]

    def _wrote(self, scope: Scope) -> None:
        self._written.add((scope.user_id, scope.workspace_id))

    # ------------------------------------------------------------ sessions
    def load_session(self, scope: Scope, session_id: str) -> LoadedSession:
        return LoadedSession(messages=tuple(self.messages.get(session_id, ())))

    def append_messages(
        self,
        scope: Scope,
        session_id: str,
        *,
        execution_id: str,
        messages: list[Message],
        expected_count: int,
        title: str,
        expected_revision: str | None = None,
    ) -> SessionRecord:
        held = self.messages.setdefault(session_id, [])
        assert len(held) == expected_count
        self._wrote(scope)
        for message in messages:
            held.append(
                StoredMessage(
                    position=len(held),
                    execution_id=execution_id,
                    created_at=NOW,
                    message=clean_message(message, self._clean),
                )
            )
        return SessionRecord(
            id=session_id,
            scope=scope,
            title=title[:80],
            created_at=NOW,
            updated_at=NOW,
            message_count=len(held),
        )

    # --------------------------------------------------------------- audit
    def append(self, scope: Scope, entry: AuditEntry) -> AuditRecord:
        if self._audit_fails:
            raise StorageError(AUDIT_FAILURE)
        self._wrote(scope)
        record = AuditRecord(
            scope=scope,
            sequence=len(self.audit) + 1,
            timestamp=NOW,
            previous_hash=GENESIS_HASH,
            hash=GENESIS_HASH,
            **entry.model_dump(),
        )
        self.audit.append(record)
        return record

    def list_records(
        self, scope: Scope, *, limit: int = 50, type_prefix: str | None = None
    ) -> tuple[AuditRecord, ...]:
        return tuple(self.audit[-limit:])

    def verify(self, scope: Scope) -> ChainStatus:
        return ChainStatus(ok=True, records=len(self.audit), head=GENESIS_HASH)

    # --------------------------------------------------------------- usage
    def reserve(
        self,
        scope: Scope,
        *,
        execution_id: str,
        currency: str,
        max_cost: Decimal | None,
        timeout_seconds: float,
        spends_nothing: bool = False,
    ) -> Reservation:
        self._wrote(scope)
        self.usage[execution_id] = RunRecord(
            execution_id=execution_id,
            started_at=NOW,
            finished_at=None,
            status="open",
            state="",
            currency=currency,
            reserved=None,
            expires_at=NOW,
            cost=None,
            known_cost=Decimal(0),
            charged=Decimal(0),
            model_calls=0,
            input_tokens=0,
            output_tokens=0,
        )
        return Reservation(execution_id=execution_id, cap=None, currency=currency)

    def settle(self, scope: Scope, execution_id: str, usage: RunUsage) -> RunRecord:
        # Without a budget there is no reservation, so an unknown cost is
        # charged at the part of it that is known.
        charged = usage.known_cost if usage.cost is None else usage.cost
        settled = self.usage[execution_id].model_copy(
            update={
                "status": "settled",
                "state": usage.state,
                "cost": usage.cost,
                "known_cost": usage.known_cost,
                "charged": charged,
                "model_calls": sum(line.calls for line in usage.lines),
                "input_tokens": sum(line.input_tokens for line in usage.lines),
                "output_tokens": sum(line.output_tokens for line in usage.lines),
            }
        )
        self.usage[execution_id] = settled
        return settled

    # --------------------------------------------------------------- facts
    def _keep(self, text: str, *, by: str, pinned: int) -> str:
        fact_id = _id("fct")
        self.facts.append({"id": fact_id, "text": text, "by": by, "pinned": pinned})
        self.append(
            self._scope,
            AuditEntry(
                type="assistant.fact.stored",
                actor=ACTOR,
                data={
                    "chars": len(text),
                    "fact": fact_id,
                    "origin": by,
                    "text_digest": _digest(text),
                },
            ),
        )
        return fact_id

    def remember(self, text: str) -> str:
        return self._keep(text, by="model", pinned=0)

    # --------------------------------------------------------------- notes
    def search(self, scope: Scope, terms: tuple[str, ...], *, limit: int = 20) -> Any:
        return tuple(
            ChunkHit(document_id=note_id, position=0, score=NOTE_SCORE)
            for note_id, _title, text in self.notes
            if any(term in text.lower() for term in terms)
        )

    def load_vectors(self, scope: Scope, *, model: str) -> tuple[ChunkVector, ...]:
        return ()

    def get_document(self, scope: Scope, document_id: str) -> DocumentRecord | None:
        for note_id, title, text in self.notes:
            if note_id == document_id:
                return DocumentRecord(
                    id=note_id,
                    scope=scope,
                    source=title,
                    title=title,
                    content_hash=content_hash(text),
                    char_count=len(text),
                    chunk_count=1,
                    created_at=NOW,
                    updated_at=NOW,
                )
        return None

    def get_chunk(self, scope: Scope, document_id: str, position: int) -> Chunk | None:
        for note_id, _title, text in self.notes:
            if note_id == document_id:
                return Chunk(position=position, text=text)
        return None

    # ------------------------------------------------------------- as JSON
    def as_json(self, *, saved: bool) -> dict[str, Any]:
        return {
            "scopes": [list(scope) for scope in sorted(self._written)],
            "messages": [
                {
                    "session": session_id,
                    "position": item.position,
                    "execution_id": item.execution_id,
                    "message": item.message.model_dump(mode="json"),
                }
                for session_id, held in self.messages.items()
                for item in held
                if saved
            ],
            "audit": [
                record.model_dump(
                    mode="json", include={"sequence", "type", "actor", "execution_id", "data"}
                )
                for record in self.audit
            ],
            "usage": [
                {
                    name: format_money(value) if isinstance(value, Decimal) else value
                    for name, value in record.model_dump(include=set(_USAGE)).items()
                }
                for record in self.usage.values()
            ],
            "facts": self.facts,
        }


# What the full-text index gives the one note of these cases. A stand-in
# has no index to compute it with.
NOTE_SCORE = 3e-06


class _Person:
    """Gives the answers of one line, in order, as a person at a terminal."""

    def __init__(self, answers: tuple[str, ...]) -> None:
        self._answers = list(answers)

    async def request(self, request: ApprovalRequest) -> ApprovalResponse:
        if not self._answers:
            return ApprovalResponse(approved=False, method="non_interactive")
        return ApprovalResponse(approved=self._answers.pop(0) == "y", method="interactive")


def ask_in_memory(case: Case, directory: Path, monkeypatch: pytest.MonkeyPatch) -> Recording:
    settings = prepare(case, directory, monkeypatch)
    recorder = Recorder()
    recorder.watch(monkeypatch)
    clean = redactor([CREDENTIAL] if CREDENTIAL in case.env.values() else [])
    stores = _Stores(case, clean)
    stopped = case.stopped
    token = CancellationToken()

    def stop() -> None:
        nonlocal stopped
        stopped = True

    def why_stopped() -> str | None:
        path = directory / STOP_FILE_NAME
        return (
            f"the stop file {path} exists (remove it, or run `vanthor stop --clear`, to go on)"
            if stopped
            else None
        )

    model = WatchedModel(
        case.model(),
        recorder,
        during=case.during,
        happens={
            CTRL_C: lambda: token.interrupt("interrupted by the user (Ctrl-C)", source="interrupt"),
            STOP_FILE: stop,
        },
    )
    chat = case.command == "chat"
    policy = WorkspacePermissionPolicy(
        WorkspacePolicy.default(settings.allowed_tools),
        user_id=case.scope.user_id,
        workspace_id=case.scope.workspace_id,
        builtin_allowlist=settings.allowed_tools,
        denied=() if chat else case.denied,
    )
    for line, answers in case.lines:
        token = CancellationToken()
        registry = builtin_registry()
        limits = settings.limits()
        context = ContextBuilder(
            budget=settings.context_budget(), max_output_tokens=settings.max_output_tokens
        )
        if chat:
            registry = _chat_registry(case, stores, clean)
            limits = limits.model_copy(
                update={"timeout_seconds": max(limits.timeout_seconds, CHAT_TURN_SECONDS)}
            )
            caps = caps_for(settings.chat_context_chars)
            context = ChatContextBuilder(
                layers=fit_layers(_layers(case, stores), caps).layers,
                caps=caps,
                max_messages=settings.max_context_messages,
                system_prompt=chat_system_prompt(registry.names()),
                max_output_tokens=settings.max_output_tokens,
            )
        audited = case.recorded or chat
        AgentRuntime(
            provider=model,
            registry=registry,
            policy=(
                AssistantPolicy(
                    policy,
                    asking={"remember"} & set(registry.names()),
                    user_id=case.scope.user_id,
                    workspace_id=case.scope.workspace_id,
                    denied=case.denied,
                )
                if chat
                else policy
            ),
            approver=_Person(answers),
            audit=stores if audited else None,
            audit_key=AUDIT_KEY if audited else None,
            model=settings.model or DEFAULT_MOCK_MODEL,
            limits=limits,
            events=EventBus(),
            prices=settings.prices(),
            stream=chat,
            context=context,
            sessions=stores if case.save or chat else None,  # type: ignore[arg-type]
            knowledge=(
                KnowledgeRetriever(stores, limit=settings.knowledge_top_k)  # type: ignore[arg-type]
                if case.memory and stores.notes
                else None
            ),
            spending=stores if case.recorded else None,
            stop_check=why_stopped,
            clean_context=clean,
        ).run_sync(
            line,
            agent_id="assistant" if chat else "default",
            session_id=_session(case) if chat or case.history else None,
            user_id=case.scope.user_id,
            workspace_id=case.scope.workspace_id,
            cancel=token,
        )
    normal = Normalizer(directory)
    return Recording(
        normal.value(
            {
                "turns": [turn.as_json() for turn in recorder.turns],
                "stored": stores.as_json(saved=case.save),
            }
        )
    )


def _chat_registry(case: Case, stores: _Stores, clean: Callable[[str], str]) -> ToolRegistry:
    registry = ToolRegistry()
    if case.tools:
        for tool in (
            builtin_registry().get("calculator"),
            remember_tool(stores.remember, clean=clean),
        ):
            if tool is not None and tool.name not in case.denied:
                if tool.name == "remember" and not case.memory:
                    continue
                registry.register(tool)
    return registry


def _layers(case: Case, stores: _Stores) -> ChatLayers:
    if not case.memory:
        return ChatLayers()
    return ChatLayers(
        pinned=tuple(
            MemoryItem("pinned", fact["id"], f"pinned note, {NOW:%Y-%m-%d}", fact["text"])
            for fact in stores.facts
            if fact["pinned"]
        )
    )


__all__ = ["Recording", "ask_cli", "ask_in_memory"]
