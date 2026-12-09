"""Retrieval: which stored chunks are relevant to a question (ADR-0017).

Storage keeps chunks (:mod:`vanthor.memory.knowledge`). This module ranks
them for one query. What a model is then shown, and how, is the context
builder's decision (:mod:`vanthor.context`). The three are separate on
purpose (ADR-0009).

Two layers:

* **Lexical**, always: the query's words are looked up in the store's
  full-text index and ranked with BM25. No model, no network, deterministic.
* **Semantic**, optional: with an :class:`Embedder`, the query is embedded
  and compared with the stored chunk embeddings by cosine similarity, in
  plain Python. The two rankings are merged with reciprocal rank fusion.

The semantic layer can fail (the embedding backend is a network service).
When it does, in any way that is not the store itself failing, retrieval
**degrades to lexical** and says so in its result. It never fails the caller
for that reason.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from typing import Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from vanthor.core.errors import EmbeddingError, StorageError
from vanthor.memory.knowledge import Chunk, ChunkHit, ChunkVector, DocumentRecord
from vanthor.memory.store import Scope

DEFAULT_TOP_K = 5
# How many candidates each layer contributes before the merge. More than the
# final count, so a chunk that is 8th in one ranking and 2nd in the other can
# still win.
DEFAULT_CANDIDATES = 20
# The constant of reciprocal rank fusion. 60 is the value from the paper that
# introduced it (Cormack, Clarke and Buettcher, 2009) and the common default.
RRF_K = 60
# Below this cosine similarity a chunk is not a semantic candidate at all. A
# nearest-neighbor search always returns *something*, so without a floor
# every question would drag in the least-unrelated chunks.
DEFAULT_MIN_SIMILARITY = 0.3
MAX_QUERY_TERMS = 32
# A query sent to an embedding backend is cut to this many characters.
MAX_EMBEDDED_QUERY_CHARS = 2000

_WORD = re.compile(r"\w+", re.UNICODE)
# Words that say nothing about what a question is about. Without this list
# "what is the plan" would match every chunk containing "the". Small on
# purpose: BM25 already gives common words little weight.
STOP_WORDS = frozenset(
    """
    a about all also am an and any are as at be been but by can could did do does for from had
    has have he her his how i if in into is it its me my no not of on or our she so some than
    that the their them then there these they this to us was we were what when where which who
    why will with would you your
    """.split()  # noqa: SIM905 - a word list reads better as words
)


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


@runtime_checkable
class Embedder(Protocol):
    """Turns text into vectors. Implemented in ``gateway/`` (it is a provider).

    ``embed`` returns one vector per text, all of the same length, and raises
    :class:`~vanthor.core.errors.EmbeddingError` when it can't.
    """

    @property
    def model(self) -> str: ...

    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


@runtime_checkable
class Searchable(Protocol):
    """What retrieval asks of a store: a search by words, the stored
    vectors of one model, and the text and the origin of what was found.

    :class:`~vanthor.memory.knowledge.KnowledgeStore` answers these four for
    project knowledge. The assistant's memory answers the same four for its
    own tables (:class:`vanthor.memory.recall.RecallView`, ADR-0024 section
    14.3), so the ranking below exists once.
    """

    def search(
        self, scope: Scope, terms: Sequence[str], *, limit: int = 20
    ) -> tuple[ChunkHit, ...]: ...

    def load_vectors(self, scope: Scope, *, model: str) -> tuple[ChunkVector, ...]: ...

    def get_document(self, scope: Scope, document_id: str) -> DocumentRecord | None: ...

    def get_chunk(self, scope: Scope, document_id: str, position: int) -> Chunk | None: ...


class RetrievedChunk(_Frozen):
    """One chunk chosen for a query, with where it came from and why."""

    document_id: str
    position: int = Field(ge=0)
    title: str
    source: str
    text: str
    # BM25 in lexical mode, the fused score in hybrid mode. Higher is better.
    # Comparable only within one retrieval.
    score: float
    # 1-based position in each layer's ranking, or None if that layer didn't
    # return the chunk.
    lexical_rank: int | None = None
    semantic_rank: int | None = None

    @property
    def ref(self) -> str:
        """A short address for events and logs: ``doc_ab12#3``."""
        return f"{self.document_id}#{self.position}"


class RetrievalResult(_Frozen):
    hits: tuple[RetrievedChunk, ...] = ()
    mode: Literal["lexical", "hybrid"] = "lexical"
    # Set when the semantic layer was configured and could not be used. The
    # hits are then lexical only.
    degraded: str | None = None


@runtime_checkable
class Retriever(Protocol):
    """What the runtime needs from retrieval: one call."""

    def retrieve(self, scope: Scope, query: str) -> RetrievalResult: ...


def query_terms(text: str, *, limit: int = MAX_QUERY_TERMS) -> tuple[str, ...]:
    """The words of ``text`` worth searching for, lowercased, in order, once each."""
    seen: dict[str, None] = {}
    for word in _WORD.findall(text.lower()):
        if len(word) > 1 and word not in STOP_WORDS:
            seen.setdefault(word)
    return tuple(seen)[:limit]


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """The cosine of the angle between two vectors: 1 same direction, 0 unrelated.

    Zero for vectors of different lengths or with no length: they can't be
    compared, and "not similar" is the safe reading. Zero as well when the
    arithmetic leaves the range of a float (a coordinate like 1e300 squares
    to infinity) or meets a NaN: this never raises and never returns
    anything but a finite number.
    """
    if len(a) != len(b) or not a:
        return 0.0
    try:
        dot = math.fsum(x * y for x, y in zip(a, b, strict=True))
        norm = math.sqrt(math.fsum(x * x for x in a)) * math.sqrt(math.fsum(y * y for y in b))
        similarity = dot / norm if norm else 0.0
    except (OverflowError, ValueError, ZeroDivisionError):
        # fsum raises OverflowError when a partial sum overflows, and
        # ValueError for infinity minus infinity.
        return 0.0
    return similarity if math.isfinite(similarity) else 0.0


def reciprocal_rank_fusion(
    rankings: Sequence[Sequence[tuple[str, int]]], *, k: int = RRF_K
) -> list[tuple[tuple[str, int], float]]:
    """Merge several rankings of the same kind of item into one.

    Each ranking is a list of keys, best first. An item scores
    ``1 / (k + rank)`` in every ranking it appears in, and the scores add up.
    Only ranks are used, never the layers' own scores: a BM25 score and a
    cosine similarity are on different scales and can't be added, but "2nd in
    one list and 5th in the other" needs no scale.
    """
    scores: dict[tuple[str, int], float] = {}
    for ranking in rankings:
        for rank, key in enumerate(ranking, start=1):
            scores[key] = scores.get(key, 0.0) + 1.0 / (k + rank)
    return sorted(scores.items(), key=lambda item: (-item[1], item[0]))


class KnowledgeRetriever:
    """Lexical retrieval over a :class:`Searchable` store, plus semantic if it can."""

    def __init__(
        self,
        store: Searchable,
        *,
        embedder: Embedder | None = None,
        limit: int = DEFAULT_TOP_K,
        candidates: int = DEFAULT_CANDIDATES,
        min_similarity: float = DEFAULT_MIN_SIMILARITY,
    ) -> None:
        if limit < 1:
            raise ValueError("limit must be at least 1")
        self._store = store
        self._embedder = embedder
        self._limit = limit
        self._candidates = max(candidates, limit)
        self._min_similarity = min_similarity

    def retrieve(self, scope: Scope, query: str) -> RetrievalResult:
        lexical = self._store.search(scope, query_terms(query), limit=self._candidates)
        lexical_keys = [(hit.document_id, hit.position) for hit in lexical]
        by_bm25 = [((hit.document_id, hit.position), hit.score) for hit in lexical]
        if self._embedder is None:
            return RetrievalResult(hits=self._resolve(scope, by_bm25, lexical_keys, []))
        try:
            semantic_keys = self._semantic(scope, query, self._embedder)
        except StorageError:
            # The store itself is broken, and the lexical layer reads the
            # same store. This is the caller's to see.
            raise
        except EmbeddingError as exc:
            # The lexical layer still works. A run should not fail because an
            # optional improvement to its context was unavailable.
            return RetrievalResult(
                hits=self._resolve(scope, by_bm25, lexical_keys, []), degraded=exc.message
            )
        except Exception as exc:
            # Anything else the optional layer can do wrong (an embedder with
            # a bug, a vector that breaks the arithmetic) is the same case:
            # no semantic layer this time. The message names the kind of
            # error and nothing from the query or the stored text.
            return RetrievalResult(
                hits=self._resolve(scope, by_bm25, lexical_keys, []),
                degraded=f"the semantic layer failed unexpectedly ({type(exc).__name__})",
            )
        fused = reciprocal_rank_fusion([lexical_keys, semantic_keys])
        return RetrievalResult(
            hits=self._resolve(scope, fused, lexical_keys, semantic_keys), mode="hybrid"
        )

    def _semantic(self, scope: Scope, query: str, embedder: Embedder) -> list[tuple[str, int]]:
        """Chunk keys by similarity to the query, best first, above the floor."""
        stored = self._store.load_vectors(scope, model=embedder.model)
        if not stored:
            return []  # nothing to compare with, so don't call the backend
        vectors = embedder.embed([query[:MAX_EMBEDDED_QUERY_CHARS]])
        if len(vectors) != 1:
            raise EmbeddingError("the embedder did not return exactly one vector for the query")
        target = vectors[0]
        scored = [
            (cosine_similarity(target, item.vector), item.document_id, item.position)
            for item in stored
            # A vector of another length is from another model that happens
            # to share the name (a re-pulled tag). It isn't comparable.
            if len(item.vector) == len(target)
        ]
        ranked = sorted(
            (entry for entry in scored if entry[0] >= self._min_similarity),
            key=lambda entry: (-entry[0], entry[1], entry[2]),
        )
        return [(document_id, position) for _, document_id, position in ranked[: self._candidates]]

    def _resolve(
        self,
        scope: Scope,
        ranked: Sequence[tuple[tuple[str, int], float]],
        lexical_keys: Sequence[tuple[str, int]],
        semantic_keys: Sequence[tuple[str, int]],
    ) -> tuple[RetrievedChunk, ...]:
        """Load the text and the document of the best ``limit`` chunks."""
        lexical_rank = {key: rank for rank, key in enumerate(lexical_keys, start=1)}
        semantic_rank = {key: rank for rank, key in enumerate(semantic_keys, start=1)}
        documents: dict[str, DocumentRecord | None] = {}
        hits: list[RetrievedChunk] = []
        for key, score in ranked:
            if len(hits) == self._limit:
                break
            document_id, position = key
            if document_id not in documents:
                documents[document_id] = self._store.get_document(scope, document_id)
            document = documents[document_id]
            chunk = self._store.get_chunk(scope, document_id, position)
            if document is None or chunk is None:
                continue  # removed between the search and now
            hits.append(
                RetrievedChunk(
                    document_id=document_id,
                    position=position,
                    title=document.title,
                    source=document.source,
                    text=chunk.text,
                    score=score,
                    lexical_rank=lexical_rank.get(key),
                    semantic_rank=semantic_rank.get(key),
                )
            )
        return tuple(hits)


__all__ = [
    "Embedder",
    "KnowledgeRetriever",
    "RetrievalResult",
    "RetrievedChunk",
    "Retriever",
    "Searchable",
    "cosine_similarity",
    "query_terms",
    "reciprocal_rank_fusion",
]
