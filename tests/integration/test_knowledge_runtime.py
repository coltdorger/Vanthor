"""Retrieval inside a run: what the model is shown, and what is recorded (ADR-0017)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from tests.conftest import FakeEmbedder, Harness
from vanthor.context.budget import ContextBudget
from vanthor.context.builder import DEFAULT_SYSTEM_PROMPT, ContextBuilder, render_reference
from vanthor.core.errors import StorageError
from vanthor.core.messages import Role
from vanthor.gateway.mock import ArithmeticMockProvider, ScriptedMockProvider, final
from vanthor.memory import (
    KnowledgeRetriever,
    RetrievalResult,
    Scope,
    SQLiteKnowledgeStore,
    SQLiteSessionStore,
)
from vanthor.observability.events import EventType, render
from vanthor.runtime.state import ExecutionState

SCOPE = Scope(user_id="local", workspace_id="personal")
FACT = "The staging server listens on port 8443."
QUESTION = "Which port does the staging server use?"


@pytest.fixture
def store(tmp_path: Path) -> SQLiteKnowledgeStore:
    ids = iter(f"doc_{number}" for number in range(1, 100))
    return SQLiteKnowledgeStore(tmp_path / "vanthor.db", id_factory=lambda: next(ids))


def put(store, name: str, chunks: list[str], scope: Scope = SCOPE) -> str:
    return store.put_document(
        scope, source=f"/notes/{name}", title=name, text="\n\n".join(chunks), chunks=chunks
    ).record.id


def events_of(harness: Harness, type_: EventType):
    return [event for event in harness.sink.events if event.type is type_]


def test_the_model_request_contains_the_retrieved_chunk(store):
    put(store, "deploy.md", [FACT, "Rollbacks are run by the on-call engineer."])
    put(store, "cats.md", ["Cats sleep most of the day."])
    provider = ScriptedMockProvider([final("8443")])
    harness = Harness(provider, knowledge=KnowledgeRetriever(store))
    execution = harness.run(QUESTION)
    assert execution.succeeded
    reference, objective = provider.requests[0].messages
    assert reference.role is Role.USER and objective.text == QUESTION
    assert FACT in reference.text
    assert "source: deploy.md | document: doc_1 | chunk: 0" in reference.text
    assert "Cats sleep" not in reference.text  # not relevant, not sent
    assert provider.requests[0].system == DEFAULT_SYSTEM_PROMPT
    assert [chunk.ref for chunk in execution.knowledge] == ["doc_1#0"]


def test_the_mock_answers_from_the_retrieved_chunk(store):
    put(store, "deploy.md", [FACT])
    harness = Harness(ArithmeticMockProvider(), knowledge=KnowledgeRetriever(store))
    assert harness.run(QUESTION).result == f"According to deploy.md (chunk 0): {FACT}"


def test_the_event_carries_ids_ranks_and_scores_and_never_the_text(store):
    put(store, "deploy.md", [FACT, "The staging database is on another server."])
    harness = Harness(ScriptedMockProvider([final("ok")]), knowledge=KnowledgeRetriever(store))
    harness.run(QUESTION)
    (event,) = events_of(harness, EventType.KNOWLEDGE_RETRIEVED)
    assert event.data["mode"] == "lexical" and event.data["injected"] == 2
    assert [(c["document_id"], c["chunk"]) for c in event.data["chunks"]] == [
        ("doc_1", 0),
        ("doc_1", 1),
    ]
    first = event.data["chunks"][0]
    assert set(first) == {"document_id", "chunk", "score", "lexical_rank", "semantic_rank"}
    assert first["lexical_rank"] == 1 and first["semantic_rank"] is None
    assert isinstance(first["score"], float)
    # Nothing of the stored text, the title or the path is in any event.
    log = "\n".join(event.model_dump_json() for event in harness.sink.events)
    # "port 8443", not "8443": a random hex id can hold those four digits (issue #118).
    for absent in ("port 8443", "listens", "deploy.md", "/notes/"):
        assert absent not in log
    assert render(event) == (
        "[KNOWLEDGE] Retrieved 2 chunk(s) by lexical search, 2 sent as untrusted reference "
        "data: doc_1#0, doc_1#1"
    )
    # It happens once, before the first model call.
    types = harness.sink.types()
    assert types.index(EventType.KNOWLEDGE_RETRIEVED) < types.index(EventType.MODEL_INVOKED)


def test_nothing_relevant_is_reported_and_nothing_is_added(store):
    put(store, "cats.md", ["Cats sleep most of the day."])
    provider = ScriptedMockProvider([final("ok")])
    harness = Harness(provider, knowledge=KnowledgeRetriever(store))
    execution = harness.run(QUESTION)
    assert execution.knowledge == ()
    assert [m.text for m in provider.requests[0].messages] == [QUESTION]
    (event,) = events_of(harness, EventType.KNOWLEDGE_RETRIEVED)
    assert event.data == {"mode": "lexical", "injected": 0, "chunks": []}
    assert render(event) == "[KNOWLEDGE] No stored knowledge matched (lexical search)"


def test_without_a_retriever_nothing_about_knowledge_happens():
    harness = Harness(ArithmeticMockProvider())
    execution = harness.run()
    assert execution.knowledge == ()
    assert not [e for e in harness.sink.events if e.type.value.startswith("knowledge.")]


def nonce_of(reference: str) -> str:
    """The random token a rendered reference message says its delimiters carry."""
    (token,) = set(re.findall(r"carries the token ([0-9a-f]{16}),", reference))
    return token


def test_every_model_call_of_a_run_carries_the_same_reference(store):
    put(store, "math.md", ["To check a sum, calculate 25 multiplied by 17 with the calculator."])
    seen = []

    class Recording(ArithmeticMockProvider):
        async def complete(self, request):
            seen.append(request)
            return await super().complete(request)

    harness = Harness(Recording(), knowledge=KnowledgeRetriever(store))
    execution = harness.run("Calculate 25 multiplied by 17")
    assert execution.result == "The result is 425."
    assert len(seen) == 2 and len(events_of(harness, EventType.KNOWLEDGE_RETRIEVED)) == 1
    first, second = (request.messages[0].text for request in seen)
    # The same chunks in the same frame. Only the delimiters' random token
    # differs: it is chosen again for every request.
    assert first == render_reference(execution.knowledge, nonce=nonce_of(first))
    assert second == render_reference(execution.knowledge, nonce=nonce_of(second))
    assert nonce_of(first) != nonce_of(second)
    assert first.replace(nonce_of(first), "") == second.replace(nonce_of(second), "")
    # After the reference: the objective, then the tool call and its result.
    assert [m.role for m in seen[1].messages] == [Role.USER, Role.USER, Role.ASSISTANT, Role.TOOL]


def test_retrieved_knowledge_is_context_and_is_never_saved_to_the_session(store, tmp_path):
    put(store, "deploy.md", [FACT])
    sessions = SQLiteSessionStore(tmp_path / "vanthor.db")
    harness = Harness(
        ScriptedMockProvider([final("It is 8443.")]),
        sessions=sessions,
        knowledge=KnowledgeRetriever(store),
    )
    execution = harness.run(QUESTION, session_id="ses_1")
    assert execution.session_saved
    assert [m.text for m in execution.messages] == [QUESTION, "It is 8443."]
    stored = [item.message.text for item in sessions.load_messages(SCOPE, "ses_1")]
    assert stored == [QUESTION, "It is 8443."]
    assert "VANTHOR_REFERENCE" not in json.dumps(stored)


def test_a_resumed_run_gets_history_then_reference_then_the_new_objective(store, tmp_path):
    put(store, "deploy.md", [FACT])
    sessions = SQLiteSessionStore(tmp_path / "vanthor.db")
    first = Harness(ArithmeticMockProvider(), sessions=sessions)
    assert first.run("Calculate 25 multiplied by 17", session_id="ses_1").succeeded
    provider = ScriptedMockProvider([final("8443")])
    harness = Harness(provider, sessions=sessions, knowledge=KnowledgeRetriever(store))
    execution = harness.run(QUESTION, session_id="ses_1")
    assert execution.history_length == 4
    sent = provider.requests[0].messages
    assert len(sent) == 6
    assert sent[4].text == render_reference(execution.knowledge, nonce=nonce_of(sent[4].text))
    assert sent[5].text == QUESTION
    # Nothing was trimmed, and the reference message is not counted as history.
    assert events_of(harness, EventType.CONTEXT_TRIMMED) == []


def test_trimming_is_reported_in_conversation_messages_not_counting_the_reference(store, tmp_path):
    put(store, "deploy.md", [FACT])
    sessions = SQLiteSessionStore(tmp_path / "vanthor.db")
    assert Harness(ArithmeticMockProvider(), sessions=sessions).run(session_id="ses_1").succeeded
    provider = ScriptedMockProvider([final("8443")])
    harness = Harness(
        provider,
        sessions=sessions,
        knowledge=KnowledgeRetriever(store),
        context=ContextBuilder(budget=ContextBudget(max_messages=3)),
    )
    harness.run(QUESTION, session_id="ses_1")
    # One reference + the objective fit in 3 messages. The 4 stored ones don't.
    assert len(provider.requests[0].messages) == 2
    (trimmed,) = events_of(harness, EventType.CONTEXT_TRIMMED)
    assert trimmed.data == {"dropped": 4, "sent": 1}


def test_chunks_over_the_knowledge_budget_are_retrieved_but_not_sent(store):
    put(store, "a.md", [f"The staging server note {index}. " + "x" * 500 for index in range(4)])
    provider = ScriptedMockProvider([final("ok")])
    harness = Harness(
        provider,
        knowledge=KnowledgeRetriever(store),
        context=ContextBuilder(budget=ContextBudget(max_knowledge_chars=1900)),
    )
    execution = harness.run(QUESTION)
    assert len(execution.knowledge) == 2
    (event,) = events_of(harness, EventType.KNOWLEDGE_RETRIEVED)
    assert len(event.data["chunks"]) == 4 and event.data["injected"] == 2
    assert "2 sent as untrusted reference data, 2 left out by the budget" in render(event)
    assert len(provider.requests[0].messages[0].text) <= 1900


def test_knowledge_is_scoped_to_the_runs_user_and_workspace(store):
    put(store, "deploy.md", [FACT])
    for user, workspace in [("bob", "personal"), ("local", "other")]:
        provider = ScriptedMockProvider([final("ok")])
        harness = Harness(provider, knowledge=KnowledgeRetriever(store))
        execution = harness.run(QUESTION, user_id=user, workspace_id=workspace)
        assert execution.knowledge == ()
        assert [m.text for m in provider.requests[0].messages] == [QUESTION]


# ---------------------------------------------------------------- failures
def test_an_unreachable_embedder_degrades_with_an_event_and_the_run_completes(store):
    embedder = FakeEmbedder()
    document = put(store, "deploy.md", [FACT])
    store.put_vectors(SCOPE, document, model=embedder.model, vectors=[embedder.vector(FACT)])
    embedder.fail = "cannot connect to ollama at http://127.0.0.1:9 (connection refused)"
    harness = Harness(
        ArithmeticMockProvider(), knowledge=KnowledgeRetriever(store, embedder=embedder)
    )
    execution = harness.run(QUESTION)
    assert execution.state is ExecutionState.COMPLETED
    assert execution.result == f"According to deploy.md (chunk 0): {FACT}"
    (degraded,) = events_of(harness, EventType.KNOWLEDGE_DEGRADED)
    assert degraded.data == {"reason": embedder.fail}
    assert render(degraded) == (
        f"[KNOWLEDGE] Semantic search unavailable, using lexical only: {embedder.fail}"
    )
    (retrieved,) = events_of(harness, EventType.KNOWLEDGE_RETRIEVED)
    assert retrieved.data["mode"] == "lexical"
    types = harness.sink.types()
    assert types.index(EventType.KNOWLEDGE_DEGRADED) < types.index(EventType.KNOWLEDGE_RETRIEVED)


def test_hybrid_retrieval_in_a_run_reports_both_ranks(store):
    embedder = FakeEmbedder()
    text = "The automobile has a new engine."
    document = put(store, "cars.md", [text])
    store.put_vectors(SCOPE, document, model=embedder.model, vectors=[embedder.vector(text)])
    harness = Harness(
        ArithmeticMockProvider(), knowledge=KnowledgeRetriever(store, embedder=embedder)
    )
    execution = harness.run("Tell me about the car")
    assert execution.result == f"According to cars.md (chunk 0): {text}"
    (retrieved,) = events_of(harness, EventType.KNOWLEDGE_RETRIEVED)
    assert retrieved.data["mode"] == "hybrid"
    assert retrieved.data["chunks"][0]["semantic_rank"] == 1
    assert "by hybrid search" in render(retrieved)


def test_a_knowledge_store_that_cannot_be_read_fails_the_run_before_any_model_call():
    class Broken:
        def retrieve(self, scope, query):
            raise StorageError("the knowledge database at X failed: disk I/O error")

    provider = ScriptedMockProvider([final("never asked")])
    harness = Harness(provider, knowledge=Broken())
    execution = harness.run(QUESTION)
    assert execution.state is ExecutionState.FAILED
    assert execution.error_code == "storage_error" and "disk I/O" in execution.error_message
    assert provider.requests == [] and execution.model_calls == 0


def test_a_huge_number_from_the_embedding_server_degrades_and_the_run_completes(store):
    """The regression test for review finding M4.

    A query embedding with a coordinate of 1e300 used to break the cosine
    arithmetic (1e300 squared is infinity) and end the run as an
    ``internal_error``. The semantic layer is optional: whatever goes wrong
    in it, the run continues on lexical search and says so.
    """
    embedder = FakeEmbedder()
    document = put(store, "deploy.md", [FACT])
    store.put_vectors(SCOPE, document, model=embedder.model, vectors=[embedder.vector(FACT)])

    class Huge(FakeEmbedder):
        def embed(self, texts):
            return [[1e300, -1e300, *embedder.vector(text)[2:]] for text in texts]

    harness = Harness(
        ArithmeticMockProvider(), knowledge=KnowledgeRetriever(store, embedder=Huge())
    )
    execution = harness.run(QUESTION)
    assert execution.state is ExecutionState.COMPLETED and execution.error_code is None
    assert execution.result == f"According to deploy.md (chunk 0): {FACT}"

    class Crashing(FakeEmbedder):
        def embed(self, texts):
            raise ZeroDivisionError("a bug in an embedder")

    harness = Harness(
        ArithmeticMockProvider(), knowledge=KnowledgeRetriever(store, embedder=Crashing())
    )
    execution = harness.run(QUESTION)
    assert execution.state is ExecutionState.COMPLETED
    assert execution.result == f"According to deploy.md (chunk 0): {FACT}"
    (degraded,) = events_of(harness, EventType.KNOWLEDGE_DEGRADED)
    assert degraded.data == {"reason": "the semantic layer failed unexpectedly (ZeroDivisionError)"}
    (retrieved,) = events_of(harness, EventType.KNOWLEDGE_RETRIEVED)
    assert retrieved.data["mode"] == "lexical" and retrieved.data["injected"] == 1


def test_a_retriever_that_crashes_ends_the_run_as_an_internal_error():
    class Crashing:
        def retrieve(self, scope, query):
            raise RuntimeError("bug")

    harness = Harness(ScriptedMockProvider([final("never asked")]), knowledge=Crashing())
    execution = harness.run(QUESTION)
    assert execution.state is ExecutionState.FAILED and execution.error_code == "internal_error"
    assert harness.sink.types()[-1] is EventType.EXECUTION_FAILED


def test_a_scope_that_is_not_a_valid_identifier_fails_before_retrieval(store):
    put(store, "deploy.md", [FACT])
    harness = Harness(ScriptedMockProvider([final("x")]), knowledge=KnowledgeRetriever(store))
    execution = harness.run(QUESTION, user_id="alice' OR '1'='1")
    assert execution.state is ExecutionState.FAILED and execution.error_code == "storage_error"
    assert execution.knowledge == ()


def test_retrieval_does_not_block_the_event_loop():
    """A slow lookup runs in a worker thread, so the run's timeout still fires."""
    import threading

    from vanthor.runtime.execution import ExecutionLimits

    release = threading.Event()

    class Slow:
        def retrieve(self, scope, query):
            release.wait(timeout=5)
            return RetrievalResult()

    harness = Harness(
        ScriptedMockProvider([final("never asked")]),
        knowledge=Slow(),
        limits=ExecutionLimits(timeout_seconds=0.2),
    )

    async def go():
        try:
            return await harness.runtime.run(QUESTION)
        finally:
            release.set()  # let the worker finish so the loop can close

    import asyncio

    execution = asyncio.run(go())
    assert execution.state is ExecutionState.TIMED_OUT and execution.error_code == "timeout"
