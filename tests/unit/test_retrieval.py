"""Ranking: lexical, semantic and their merge (ADR-0017 sections 5 and 6)."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from tests.conftest import FakeEmbedder
from vanthor.core.errors import StorageError
from vanthor.memory import KnowledgeRetriever, Retriever, Scope, SQLiteKnowledgeStore
from vanthor.memory.retrieval import (
    Embedder,
    cosine_similarity,
    query_terms,
    reciprocal_rank_fusion,
)

SCOPE = Scope(user_id="local", workspace_id="personal")


@pytest.fixture
def store(tmp_path: Path) -> SQLiteKnowledgeStore:
    ids = iter(f"doc_{number}" for number in range(1, 100))
    return SQLiteKnowledgeStore(tmp_path / "vanthor.db", id_factory=lambda: next(ids))


def put(store, name: str, chunks: list[str], embedder: FakeEmbedder | None = None) -> str:
    record = store.put_document(
        SCOPE, source=f"/notes/{name}", title=name, text="\n\n".join(chunks), chunks=chunks
    ).record
    if embedder is not None:
        vectors = [embedder.vector(chunk) for chunk in chunks]
        store.put_vectors(SCOPE, record.id, model=embedder.model, vectors=vectors)
    return record.id


def refs(result) -> list[str]:
    return [hit.ref for hit in result.hits]


# ---------------------------------------------------------------- the pieces
def test_query_terms_are_lowercase_unique_and_without_stop_words():
    assert query_terms("Which port does the Staging server use? The STAGING one!") == (
        "port",
        "staging",
        "server",
        "use",
        "one",
    )
    assert query_terms("what is the of a") == ()
    assert query_terms("") == ()
    assert query_terms("déjà vu x 42") == ("déjà", "vu", "42")  # one-letter words are dropped
    assert len(query_terms(" ".join(f"w{i}" for i in range(100)))) == 32


def test_cosine_similarity():
    assert cosine_similarity([1, 0], [1, 0]) == pytest.approx(1.0)
    assert cosine_similarity([1, 0], [0, 1]) == pytest.approx(0.0)
    assert cosine_similarity([1, 0], [-1, 0]) == pytest.approx(-1.0)
    assert cosine_similarity([1, 1], [2, 2]) == pytest.approx(1.0)  # length doesn't matter
    assert cosine_similarity([1, 2, 3], [3, 2, 1]) == pytest.approx(10 / 14)
    # Not comparable: different lengths, empty, or no direction.
    assert cosine_similarity([1, 0], [1, 0, 0]) == 0.0
    assert cosine_similarity([], []) == 0.0
    assert cosine_similarity([0, 0], [1, 1]) == 0.0


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ([1e300, 1.0], [1e300, 1.0]),  # the squares overflow to infinity
        ([1e300, -1e300], [1e300, 1e300]),  # infinity minus infinity
        ([1.7e308, 1.7e308], [1.0, 1.0]),  # a partial sum overflows
        ([float("inf"), 1.0], [1.0, 1.0]),
        ([float("nan"), 1.0], [1.0, 1.0]),
        ([1e-200, 1e-200], [1e-200, 1e-200]),  # the squares underflow to zero
    ],
)
def test_cosine_similarity_never_raises_and_is_always_finite(a, b):
    """Review finding M4: a huge coordinate must not crash retrieval."""
    assert cosine_similarity(a, b) == 0.0
    assert cosine_similarity(b, a) == 0.0


def test_reciprocal_rank_fusion_rewards_agreement():
    a, b, c, d = ("doc", 0), ("doc", 1), ("doc", 2), ("doc", 3)
    fused = reciprocal_rank_fusion([[a, b, c], [b, d, a]], k=60)
    assert [key for key, _ in fused] == [b, a, d, c]
    scores = dict(fused)
    assert scores[b] == pytest.approx(1 / 62 + 1 / 61)  # 2nd in one list, 1st in the other
    assert scores[c] == pytest.approx(1 / 63)  # in one list only
    assert reciprocal_rank_fusion([]) == []
    # A tie is broken by the key, so the order never depends on dict order.
    assert [key for key, _ in reciprocal_rank_fusion([[b], [a]])] == [a, b]


def test_the_classes_satisfy_their_protocols(store):
    assert isinstance(KnowledgeRetriever(store), Retriever)
    assert isinstance(FakeEmbedder(), Embedder)


# ---------------------------------------------------------------- lexical
def test_lexical_retrieval_returns_the_matching_chunks_with_their_source(store):
    deploy = put(store, "deploy.md", ["The staging server listens on port 8443.", "Rollback."])
    put(store, "cats.md", ["Cats sleep most of the day."])
    result = KnowledgeRetriever(store).retrieve(SCOPE, "Which port does the staging server use?")
    assert result.mode == "lexical" and result.degraded is None
    (hit,) = result.hits
    assert (hit.document_id, hit.position, hit.title) == (deploy, 0, "deploy.md")
    assert hit.source == "/notes/deploy.md"
    assert hit.text == "The staging server listens on port 8443."
    assert (hit.lexical_rank, hit.semantic_rank) == (1, None)
    assert hit.ref == f"{deploy}#0"


def test_nothing_relevant_means_no_hits(store):
    put(store, "cats.md", ["Cats sleep most of the day."])
    retriever = KnowledgeRetriever(store)
    assert retriever.retrieve(SCOPE, "What is the airspeed of a swallow?").hits == ()
    assert retriever.retrieve(SCOPE, "what is the").hits == ()  # only stop words
    assert (
        KnowledgeRetriever(store).retrieve(Scope(user_id="b", workspace_id="w"), "cats").hits == ()
    )


def test_the_limit_caps_the_hits_and_keeps_the_best(store):
    put(store, "a.md", [f"Server {index} " + "server " * index for index in range(1, 9)])
    result = KnowledgeRetriever(store, limit=3).retrieve(SCOPE, "server")
    assert len(result.hits) == 3
    assert [hit.lexical_rank for hit in result.hits] == [1, 2, 3]
    assert result.hits[0].score >= result.hits[1].score >= result.hits[2].score
    with pytest.raises(ValueError, match="limit"):
        KnowledgeRetriever(store, limit=0)


# ---------------------------------------------------------------- semantic
def test_semantic_retrieval_finds_what_shares_no_word_with_the_query(store):
    embedder = FakeEmbedder()
    cars = put(store, "cars.md", ["The automobile has a new engine."], embedder)
    put(store, "cats.md", ["A kitten will purr."], embedder)
    # "car" is in neither chunk, so lexical search alone finds nothing.
    assert KnowledgeRetriever(store).retrieve(SCOPE, "Tell me about the car").hits == ()
    result = KnowledgeRetriever(store, embedder=embedder).retrieve(SCOPE, "Tell me about the car")
    assert result.mode == "hybrid" and result.degraded is None
    assert refs(result) == [f"{cars}#0"]
    assert (result.hits[0].lexical_rank, result.hits[0].semantic_rank) == (None, 1)
    assert result.hits[0].score == pytest.approx(1 / 61)
    assert embedder.calls == [["Tell me about the car"]]  # the query, once


def test_hybrid_puts_a_chunk_both_layers_agree_on_first(store):
    embedder = FakeEmbedder()
    doc = put(
        store,
        "mixed.md",
        [
            "The release notes mention a kitten.",  # lexical match on "kitten" only
            "A feline will purr when it sees a kitten.",  # both layers
            "The cat and the feline purr and purr.",  # semantic only
        ],
        embedder,
    )
    result = KnowledgeRetriever(store, embedder=embedder).retrieve(SCOPE, "kitten")
    assert refs(result)[0] == f"{doc}#1"
    best = result.hits[0]
    assert best.lexical_rank is not None and best.semantic_rank is not None
    assert best.score == pytest.approx(1 / (60 + best.lexical_rank) + 1 / (60 + best.semantic_rank))
    assert set(refs(result)) == {f"{doc}#0", f"{doc}#1", f"{doc}#2"}


def test_chunks_below_the_similarity_floor_are_not_semantic_candidates(store):
    embedder = FakeEmbedder()
    put(store, "cats.md", ["A kitten will purr."], embedder)
    # A question about deploys is unrelated to the only stored chunk. Nearest
    # neighbor would still return it. The floor says it isn't a match.
    retriever = KnowledgeRetriever(store, embedder=embedder)
    assert retriever.retrieve(SCOPE, "how do we deploy the release").hits == ()
    # With the floor removed it comes back, which is what the floor prevents.
    loose = KnowledgeRetriever(store, embedder=embedder, min_similarity=-1.0)
    assert len(loose.retrieve(SCOPE, "how do we deploy the release").hits) == 1


def test_vectors_from_another_embedding_model_are_not_mixed_in(store):
    """Change the model and the old vectors are simply not there for it."""
    old = FakeEmbedder("embed-old")
    put(store, "cars.md", ["The automobile has a new engine."], old)
    new = FakeEmbedder("embed-new")
    result = KnowledgeRetriever(store, embedder=new).retrieve(SCOPE, "Tell me about the car")
    assert result.mode == "hybrid" and result.hits == ()
    # Nothing was stored under the new model, so the backend wasn't even asked.
    assert new.calls == []
    # The old model still finds its own vectors.
    assert len(KnowledgeRetriever(store, embedder=old).retrieve(SCOPE, "the car").hits) == 1


def test_stored_vectors_of_another_dimension_are_skipped(store):
    embedder = FakeEmbedder()
    doc = put(store, "cars.md", ["The automobile has a new engine."])
    # The same model name, but the stored vector has 2 numbers and the query 4:
    # a model tag that was re-pulled as something else.
    store.put_vectors(SCOPE, doc, model=embedder.model, vectors=[[1.0, 0.0]])
    result = KnowledgeRetriever(store, embedder=embedder).retrieve(SCOPE, "Tell me about the car")
    assert result.mode == "hybrid" and result.hits == ()


def test_an_unreachable_embedder_degrades_to_lexical(store):
    embedder = FakeEmbedder()
    cars = put(store, "cars.md", ["The automobile has a new engine."], embedder)
    embedder.fail = "cannot connect to ollama at http://127.0.0.1:1 (connection refused)"
    result = KnowledgeRetriever(store, embedder=embedder).retrieve(SCOPE, "the automobile engine")
    assert result.mode == "lexical"
    assert result.degraded == embedder.fail
    assert refs(result) == [f"{cars}#0"]  # the lexical layer still answered
    assert result.hits[0].semantic_rank is None


def test_an_embedder_that_returns_the_wrong_number_of_vectors_degrades(store):
    class TwoForOne(FakeEmbedder):
        def embed(self, texts):
            return [[1.0, 0.0, 0.0, 0.1], [1.0, 0.0, 0.0, 0.1]]

    embedder = TwoForOne()
    put(store, "cars.md", ["The automobile has a new engine."], FakeEmbedder())
    result = KnowledgeRetriever(store, embedder=embedder).retrieve(SCOPE, "automobile")
    assert result.mode == "lexical" and "exactly one vector" in (result.degraded or "")
    assert len(result.hits) == 1


def test_any_failure_of_the_semantic_layer_that_is_not_storage_degrades(store):
    embedder = FakeEmbedder()
    put(store, "deploy.md", ["The staging server listens on port 8443."], embedder)

    class Buggy(FakeEmbedder):
        def embed(self, texts):
            raise OverflowError("math range error with a secret query in it")

    result = KnowledgeRetriever(store, embedder=Buggy()).retrieve(SCOPE, "staging port")
    assert result.mode == "lexical" and len(result.hits) == 1
    # The kind of error, and nothing the error said.
    assert result.degraded == "the semantic layer failed unexpectedly (OverflowError)"

    class Huge(FakeEmbedder):
        def embed(self, texts):
            return [[1e300] * len(embedder.vector(text)) for text in texts]

    result = KnowledgeRetriever(store, embedder=Huge()).retrieve(SCOPE, "staging port")
    assert len(result.hits) == 1 and result.hits[0].lexical_rank == 1
    assert result.hits[0].semantic_rank is None  # not comparable, so not a candidate


def test_a_storage_failure_in_the_semantic_layer_is_not_hidden_as_degradation(store, monkeypatch):
    embedder = FakeEmbedder()
    put(store, "deploy.md", ["The staging server listens on port 8443."], embedder)

    def broken(scope, *, model):
        raise StorageError("a stored embedding does not have the size its row declares")

    monkeypatch.setattr(store, "load_vectors", broken)
    with pytest.raises(StorageError, match="stored embedding"):
        KnowledgeRetriever(store, embedder=embedder).retrieve(SCOPE, "staging port")


def test_a_long_query_is_cut_before_it_is_embedded(store):
    embedder = FakeEmbedder()
    put(store, "cars.md", ["The automobile has a new engine."], embedder)
    KnowledgeRetriever(store, embedder=embedder).retrieve(SCOPE, "car " * 2000)
    assert len(embedder.calls[0][0]) == 2000


def test_a_chunk_removed_between_ranking_and_loading_is_left_out(store):
    doc = put(store, "a.md", ["The staging server.", "The staging port."])

    class Racing(KnowledgeRetriever):
        def _resolve(self, scope, ranked, lexical_keys, semantic_keys):
            store.remove_document(SCOPE, doc)
            return super()._resolve(scope, ranked, lexical_keys, semantic_keys)

    assert Racing(store).retrieve(SCOPE, "staging").hits == ()


def test_the_fake_embedder_behaves_like_an_embedding_model():
    embedder = FakeEmbedder()
    car, automobile, cat = (embedder.vector(t) for t in ("car", "automobile engine", "cat"))
    assert cosine_similarity(car, automobile) > 0.9 > 0.3 > cosine_similarity(car, cat)
    assert not math.isclose(sum(embedder.vector("nothing topical")), 0.0)
