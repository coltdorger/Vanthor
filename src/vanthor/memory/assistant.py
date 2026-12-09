"""What the assistant remembers (ADR-0024, section 14, and section 19).

The types, the bounds and the protocols. No SQL: the adapter is
:mod:`vanthor.memory.sqlite_assistant`, and it is the only module with a
statement for these tables.

**Who may read this.** ``vanthor chat`` and ``vanthor memory``, and nothing
else: not the worker, not ``vanthor run``, not Forge and not ``agents/``. A
background agent's task still starts with an empty conversation (ADR-0020,
decisions 6 and 40). ``tests/security/test_assistant_gate.py`` reads the
sources for it.

Three kinds of memory, and each is a different promise:

* A **fact** is a short text a person approved word for word: typed with
  ``/remember``, or worded by the model and accepted at the terminal. It is
  stored exactly as it was shown.
* A **summary** is what a model wrote about older turns of one session. It
  is the one text here no person approved, which is why it is bounded,
  marked as data wherever a model is shown it, and listed and deletable
  with ``vanthor memory``.
* A **recalled piece** is an old turn of one session, word for word, kept so
  that a later line can find it again. It is searched only by the session
  it came from.

Every text of the three is untrusted data on its way into a model's
context: the context builder frames it (:mod:`vanthor.context.assistant`).
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from datetime import datetime
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from vanthor.memory.proposals import shown_as_stored
from vanthor.memory.store import IDENTIFIER_PATTERN, Scope

# The session ``vanthor chat`` opens when it is given no other: one
# conversation per workspace, so that "it" is one thing with one memory.
DEFAULT_SESSION = "assistant"

# --- Bounds. Constants: a change to one is an ADR (ADR-0024, decision 81).
MAX_FACT_CHARS = 500
MAX_FACTS = 2_000
MAX_SUMMARY_CHARS = 2_000
# What of old turns one summarising call is shown.
MAX_SUMMARY_INPUT_CHARS = 24_000
# One recalled piece. A turn longer than this is several pieces. Small on
# purpose: a piece is sent whole or not at all, and at the total of a
# private assistant (8,000 characters) the assistant's half of the
# "retrieved" cap is 666 characters. A larger piece would never be sent.
MAX_PIECE_CHARS = 400
# How many stored rows one search reads, newest first. The ranking is done
# in this process (decision 82), so this is what bounds a turn's own work.
MAX_SCANNED_ROWS = 20_000
MAX_VECTOR_DIMENSIONS = 8_192
MAX_MODEL_NAME_CHARS = 200

# What one turn sends, in characters (section 14.2). ``DEFAULT_TOTAL_CHARS``
# is the default of ``VANTHOR_CHAT_CONTEXT_CHARS``, and the caps below are
# the caps at that total. At a smaller total each cap shrinks in proportion
# (:func:`caps_for`), and at a larger one it stays where it is: a larger
# window buys more recent turns, not more of a model's own summaries.
DEFAULT_TOTAL_CHARS = 48_000
MIN_TOTAL_CHARS = 4_000
MAX_TOTAL_CHARS = 2_000_000
PINNED_CAP = 2_000
SUMMARIES_CAP = 6_000
RETRIEVED_CAP = 8_000
REPORTS_CAP = 8_000
STATUS_CAP = 1_000

# Hand-offs (section 14.5).
MAX_HANDOFFS_PER_TURN = 1
MAX_OPEN_HANDOFFS = 5
MAX_HANDOFF_OBJECTIVE_CHARS = 2_000
MAX_TARGETS = 32
MAX_RECEIPT_NOTE_CHARS = 300

# The two tools that exist only in ``vanthor chat`` (decision 17).
REMEMBER_TOOL = "remember"
HAND_OFF_TOOL = "hand_off"
CHAT_TOOLS: frozenset[str] = frozenset({REMEMBER_TOOL, HAND_OFF_TOOL})

# The kinds of agent outside VANTHOR a hand-off can name. In v0.8 each is
# represented only by a fake that records the request (section 19.3):
# nothing is started and nothing is sent.
EXTERNAL_KINDS: tuple[str, ...] = ("claude_code", "cursor", "grok")

FactOrigin = Literal["person", "model"]
# Who wrote a recalled piece. "": a piece stored before pieces had a role
# (a whole turn, with its labels inside the text).
PieceRole = Literal["", "person", "assistant"]
TargetKind = Literal["agent", "external"]

_WORD = re.compile(r"\w+", re.UNICODE)
# BM25's two constants, at their usual values.
_BM25_K1 = 1.5
_BM25_B = 0.75


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Fact(_Frozen):
    """One text a person approved. ``origin`` says who worded it."""

    id: str = Field(pattern=IDENTIFIER_PATTERN)
    text: str = Field(min_length=1, max_length=MAX_FACT_CHARS)
    pinned: bool = False
    origin: FactOrigin = "person"
    created_at: datetime
    updated_at: datetime


class Summary(_Frozen):
    """What a model wrote about a range of one session's older turns.

    ``first_position`` and ``last_position`` are message positions of the
    session (inclusive), and ``covers_from`` and ``covers_to`` when those
    messages were stored. ``level`` is 1 for a summary of turns and one
    more each time summaries were summarised again: memory of old
    conversation gets vaguer with age, and this number says how often.
    ``edited``: a person replaced the model's text with their own.
    """

    id: str = Field(pattern=IDENTIFIER_PATTERN)
    session_id: str = Field(pattern=IDENTIFIER_PATTERN)
    first_position: int = Field(ge=0)
    last_position: int = Field(ge=0)
    covers_from: datetime
    covers_to: datetime
    level: int = Field(default=1, ge=1)
    text: str = Field(min_length=1, max_length=MAX_SUMMARY_CHARS)
    edited: bool = False
    created_at: datetime


class Piece(_Frozen):
    """What one side said in an old turn of one session (or a part of it),
    word for word. ``role`` is who: the harness's own fact, kept beside the
    text and never inside it, so nothing in a text can claim another
    speaker (decision 102)."""

    id: str = Field(pattern=IDENTIFIER_PATTERN)
    session_id: str = Field(pattern=IDENTIFIER_PATTERN)
    # The position of the turn's first message in the session.
    position: int = Field(ge=0)
    said_at: datetime
    text: str = Field(min_length=1, max_length=MAX_PIECE_CHARS)
    role: PieceRole = ""


class NewPiece(_Frozen):
    position: int = Field(ge=0)
    said_at: datetime
    text: str = Field(min_length=1, max_length=MAX_PIECE_CHARS)
    role: PieceRole = ""


class Found(_Frozen):
    """One stored text a search brought back: a fact or a recalled piece."""

    kind: Literal["fact", "turn"]
    id: str
    text: str
    when: datetime
    score: float
    lexical_rank: int | None = None
    semantic_rank: int | None = None
    # Of a recalled piece: who wrote it ("" for a fact, and for a piece
    # stored before pieces had a role).
    role: PieceRole = ""


class Target(_Frozen):
    """One name ``hand_off`` may hand to: a person allowed it."""

    name: str = Field(pattern=IDENTIFIER_PATTERN)
    kind: TargetKind
    added_at: datetime
    added_by: str


class Handoff(_Frozen):
    """One request the assistant handed on, after a person said yes.

    ``kind`` ``agent``: ``task_id`` is the task in the queue. ``external``:
    a simulated dispatch (section 19.3). ``task_id`` is empty, nothing
    ran, and ``acknowledgement`` is the fake's canned answer.
    ``reported_at``: when the answer was put in front of the conversation,
    once.
    """

    id: str = Field(pattern=IDENTIFIER_PATTERN)
    session_id: str = Field(pattern=IDENTIFIER_PATTERN)
    kind: TargetKind
    target: str
    task_id: str = ""
    objective: str = Field(min_length=1, max_length=MAX_HANDOFF_OBJECTIVE_CHARS)
    acknowledgement: str = Field(default="", max_length=MAX_RECEIPT_NOTE_CHARS)
    created_at: datetime
    created_by: str
    reported_at: datetime | None = None


class Inventory(_Frozen):
    """What is stored, as counts. The harness's own numbers: what the model
    says about its memory is an answer like any other."""

    pinned: int = 0
    facts: int = 0
    summaries: int = 0
    covers_from: datetime | None = None
    covers_to: datetime | None = None
    pieces: int = 0
    vectors: int = 0
    handoffs: int = 0


class LayerCaps(_Frozen):
    """The caps of one request's layers, inside its total."""

    total: int = Field(ge=MIN_TOTAL_CHARS)
    pinned: int = Field(ge=0)
    summaries: int = Field(ge=0)
    retrieved: int = Field(ge=0)
    reports: int = Field(ge=0)
    status: int = Field(ge=0)


def caps_for(total: int) -> LayerCaps:
    """The caps for a request of ``total`` characters.

    At the default total they are the constants. Below it each is the same
    share of the total that it is of the default, so a small private
    assistant (8,000 characters, section 14.7) still has every layer and
    half its request left for recent turns. Above it they do not grow.
    """
    share = min(total, DEFAULT_TOTAL_CHARS) / DEFAULT_TOTAL_CHARS
    return LayerCaps(
        total=total,
        pinned=math.floor(PINNED_CAP * share),
        summaries=math.floor(SUMMARIES_CAP * share),
        retrieved=math.floor(RETRIEVED_CAP * share),
        reports=math.floor(REPORTS_CAP * share),
        status=math.floor(STATUS_CAP * share),
    )


def drawn(text: str, *, lines: bool = False) -> bool:
    """Whether a terminal draws every character of ``text``, so that what a
    person approved on a screen is exactly what is stored or handed on.

    The rule a proposal of knowledge is held to
    (:func:`vanthor.memory.proposals.shown_as_stored`): nothing Python does
    not call printable, none of the printable blanks (the Braille blank,
    the Hangul fillers), nothing that is never drawn. ``lines``: line feed
    and tab are allowed, as in an objective. A fact is one line.
    """
    if not lines and ("\n" in text or "\t" in text):
        return False
    return shown_as_stored(text)


def words_of(text: str) -> list[str]:
    """The words of ``text`` as a search compares them: lowercased."""
    return [word for word in _WORD.findall(text.lower()) if len(word) > 1]


def rank_by_words(
    terms: Sequence[str], rows: Sequence[tuple[str, str]], *, limit: int
) -> list[tuple[str, float]]:
    """``rows`` (a key and a text each) that share a word with ``terms``,
    best first, as ``(key, score)``. BM25, computed here.

    Deterministic, with no index to keep in step with the rows and nothing
    of any other scope in its numbers: the caller hands in one scope's
    rows. It finds what shares a word with the line and misses what only
    means the same, and it does not stem: "deploy" does not find
    "deployed". Embeddings are the layer for meaning (decision 82).
    """
    wanted = list(dict.fromkeys(term.lower() for term in terms))
    if not wanted or not rows:
        return []
    counted = [(key, _counts(text)) for key, text in rows]
    lengths = [sum(counts.values()) for _, counts in counted]
    average = (sum(lengths) / len(lengths)) or 1.0
    containing = {term: sum(1 for _, counts in counted if term in counts) for term in wanted}
    scored: list[tuple[str, float]] = []
    for (key, counts), length in zip(counted, lengths, strict=True):
        score = 0.0
        for term in wanted:
            frequency = counts.get(term, 0)
            if not frequency:
                continue
            rarity = math.log(
                1 + (len(counted) - containing[term] + 0.5) / (containing[term] + 0.5)
            )
            score += (
                rarity
                * frequency
                * (_BM25_K1 + 1)
                / (frequency + _BM25_K1 * (1 - _BM25_B + _BM25_B * length / average))
            )
        if score > 0:
            scored.append((key, score))
    scored.sort(key=lambda item: (-item[1], item[0]))
    return scored[:limit]


def _counts(text: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for word in words_of(text):
        counts[word] = counts.get(word, 0) + 1
    return counts


class DispatchLog(Protocol):
    """What a simulated external agent records a request with."""

    def record_dispatch(
        self,
        scope: Scope,
        session_id: str,
        *,
        kind: str,
        objective: str,
        acknowledgement: str,
        actor: str,
    ) -> Handoff: ...


__all__ = [
    "CHAT_TOOLS",
    "DEFAULT_SESSION",
    "DEFAULT_TOTAL_CHARS",
    "EXTERNAL_KINDS",
    "HAND_OFF_TOOL",
    "MAX_FACT_CHARS",
    "MAX_HANDOFFS_PER_TURN",
    "MAX_HANDOFF_OBJECTIVE_CHARS",
    "MAX_OPEN_HANDOFFS",
    "MAX_PIECE_CHARS",
    "MAX_SUMMARY_CHARS",
    "MAX_SUMMARY_INPUT_CHARS",
    "MAX_TARGETS",
    "MAX_TOTAL_CHARS",
    "MIN_TOTAL_CHARS",
    "REMEMBER_TOOL",
    "DispatchLog",
    "Fact",
    "Found",
    "Handoff",
    "Inventory",
    "LayerCaps",
    "NewPiece",
    "Piece",
    "PieceRole",
    "Summary",
    "Target",
    "caps_for",
    "drawn",
    "rank_by_words",
    "words_of",
]
