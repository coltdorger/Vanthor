"""Conflicts: answers of one task's children that do not agree (ADR-0021,
slice 4, section 18).

A task may hand the same question to more than one agent, or to one agent
twice. When the answers differ, the run that reads them should know that
it is looking at a disagreement, and that nobody resolved it. This module
finds such answers. It decides nothing else: **the harness does not pick
one**, does not order them by merit, and holds no answer back.

**"Disagree" is something this module can decide without a model.** Only
the children of one task are compared, only delegated *work* (never a
check), and only work that completed with an answer. Two of them are *about
the same thing* when their requests are the same text in canonical form
(:func:`canonical`: lenient, so that differently typed requests are still
compared). Within such a group:

* ``answers``: the answers are not all the same text. Answers are compared
  strictly (:func:`answer_form`: only line endings and white space at the
  end of lines are ignored), because calling two answers the same hides a
  mark;
* ``verdicts``: the answers are the same text, and of the verdicts the
  harness read for them one is ``accepted`` and another ``rejected``.

**What that misses, and what it over-reports.** It is a comparison of
characters:

* Two requests that ask the same thing in different words are not seen as
  the same request, so contradicting answers to them are **not marked**.
  The absence of a mark is not agreement.
* Two answers that say the same thing in different words ("4" and "The
  result is 4."), or in another case or spelling ("Yes" and "yes"), **are
  marked**. A mark says "not the same text", not "contradict each other".
* A single answer that its check rejected is not a conflict here: it is
  shown with its verdict already (section 17).
* Answers that agree are not confirmed by agreeing. Two agents on one model
  share its mistakes.

So the mark is a pointer for a reader, with false positives and false
negatives a person should know. Marking too much costs a model or a
person a second look. A harness that *chose* between answers by a rule
this crude would be wrong silently.

The comparison is made on every read, from the stored rows. Nothing is
stored about it, so nothing can go stale: a child that is pruned or that
completes later changes what the next read says.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from typing import Literal, NamedTuple

from vanthor.memory.delegated import DelegatedResult
from vanthor.memory.knowledge import clean_text

ConflictKind = Literal["answers", "verdicts"]
# The words a person and a model are shown for each kind.
CONFLICT_WORDS: dict[str, str] = {
    "answers": "answers differ",
    "verdicts": "verdicts differ",
}


class Compared(NamedTuple):
    """What of one child is compared. ``verdict`` is the word the harness
    read for its answer, or "" when there is none that could be read."""

    key: str
    request: str
    answer: str
    verdict: str = ""


def canonical(text: str) -> str:
    """A **request** as it is compared: one canonical spelling with nothing
    invisible (:func:`~vanthor.memory.knowledge.clean_text`), every run of
    white space one space, no blank edges, case folded. So a trailing
    newline, a fullwidth digit or a capital letter does not make two
    requests different ones. Lenient on purpose: treating two requests as
    the same only means their answers are compared.

    Never used for an answer: see :func:`answer_form`."""
    return " ".join(clean_text(text).split()).casefold()


def answer_form(text: str) -> str:
    """An **answer** as it is compared: one kind of line ending, no white
    space at the end of a line, no blank lines at the end. Nothing else is
    touched.

    Strict on purpose, and the opposite of :func:`canonical`. Treating two
    answers as the same *hides* a mark, and the lenient form does that to
    answers that differ in what they say: NFKC reads ``10⁵`` as ``105`` and
    ``H₂O`` as ``H2O``, case folding reads ``True`` as ``true``, and
    collapsing white space reads two pieces of code that differ only in
    indentation as one. The price is the other error: a fullwidth 4 and
    ``4``, or ``Yes`` and ``yes``, are marked. A mark only asks for a second look."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "\n".join(line.rstrip() for line in lines).rstrip("\n")


def digest(text: str) -> str:
    """SHA-256 of a request's canonical form: what requests are grouped by."""
    return hashlib.sha256(canonical(text).encode("utf-8")).hexdigest()


def answer_digest(text: str) -> str:
    """SHA-256 of an answer's form: what answers are compared by."""
    return hashlib.sha256(answer_form(text).encode("utf-8")).hexdigest()


def find_conflicts(items: Sequence[Compared]) -> dict[str, tuple[int, ConflictKind]]:
    """Which of ``items`` are in conflict: for each such key, the number of
    its group (from 1, in the order the groups' first members stand in
    ``items``) and the kind. An item that is in no conflict is not in the
    result. A request that is empty in canonical form is compared with
    nothing: it says nothing about what was asked."""
    groups: dict[str, list[Compared]] = {}
    for item in items:
        if canonical(item.request):
            groups.setdefault(digest(item.request), []).append(item)
    found: dict[str, tuple[int, ConflictKind]] = {}
    number = 0
    for members in groups.values():
        if len(members) < 2:
            continue
        kind: ConflictKind | None = None
        if len({answer_digest(member.answer) for member in members}) > 1:
            kind = "answers"
        elif {"accepted", "rejected"} <= {member.verdict for member in members}:
            kind = "verdicts"
        if kind is None:
            continue
        number += 1
        for member in members:
            found[member.key] = (number, kind)
    return found


def marked(results: Sequence[DelegatedResult]) -> tuple[DelegatedResult, ...]:
    """``results`` (the children of one task, texts as stored) with the
    conflicts among them marked, and the members of a conflict next to each
    other: where the first of them stood, in the order they were delegated.
    Everything else keeps its place. Nothing is left out, and nothing is
    chosen."""
    compared = [
        Compared(
            key=result.task_id,
            request=result.objective,
            answer=result.result,
            verdict=(
                result.verification.verdict
                if result.verification is not None
                and result.verification.verdict is not None
                and result.verification.parsed
                else ""
            ),
        )
        for result in results
        if result.status == "completed" and result.result is not None and not result.to_check
    ]
    found = find_conflicts(compared)
    if not found:
        return tuple(results)
    updated = [
        result.model_copy(
            update={
                "conflict": found[result.task_id][0],
                "conflict_kind": found[result.task_id][1],
            }
        )
        if result.task_id in found and result.status == "completed"
        else result
        for result in results
    ]
    ordered: list[DelegatedResult] = []
    placed: set[int] = set()
    for result in updated:
        if result.conflict and result.conflict in placed:
            continue
        if result.conflict:
            placed.add(result.conflict)
            ordered.extend(other for other in updated if other.conflict == result.conflict)
        else:
            ordered.append(result)
    return tuple(ordered)
