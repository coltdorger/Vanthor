"""What a run is shown of the tasks its own task delegated (ADR-0021).

Only the data, and how it is made ready. This module is what the context
builder and the runtime import: it knows nothing of the queue, of agents or
of how a delegation is decided (:mod:`vanthor.memory.delegation`).

**Every text here was written by a model.** The objective of a delegated
task is what the delegating run asked for, and the result is what the
child's run answered. Neither is an instruction to anyone. Before a model
is shown either, :func:`prepared` cleans it of secrets and then cuts it to
size, in that order and in one function, so that no caller can cut a text
inside a secret and leave the first half (ADR-0020, section 11.1). The
context builder then puts it between delimiters and says what it is.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# What of a child's answer its parent's next run is shown, and what of the
# objective the child was given (the parent's own earlier words).
MAX_DELEGATED_RESULT_CHARS = 4_000
MAX_SHOWN_OBJECTIVE_CHARS = 500
# What marks a text that was cut, so that a model does not take a cut
# answer for a whole one.
CUT_MARK = " [cut]"

# ``removed``: the child's row is gone (a prune took it). ``unreadable``:
# the stored row that links the child to its parent is not valid, so
# nothing of the child is passed on.
ChildStatus = Literal[
    "queued", "running", "completed", "failed", "cancelled", "removed", "unreadable"
]
# What a check of a child's answer can conclude (ADR-0021, section 17). The
# harness reads one of these three words from the checking run's answer, and
# nothing else of that answer is taken for a verdict.
Verdict = Literal["accepted", "rejected", "unsure"]
# What of a checker's reason a parent's run is shown.
MAX_VERDICT_REASON_CHARS = 300


class Verification(BaseModel):
    """What a parent's run is shown of the check of one child's answer: the
    task that checked it, how that task stands, and the verdict the harness
    read. ``reason`` was written by a model: untrusted data, to be
    delimited."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: str
    agent_id: str
    status: ChildStatus
    # None: there is no verdict (the check is not over, or it did not
    # complete). Never a guess: a check that failed is not an acceptance.
    verdict: Verdict | None = None
    # False with a verdict: the checking run completed and its answer did
    # not end in a verdict the harness could read. Recorded as ``unsure``.
    parsed: bool = True
    reason: str = ""


class DelegatedResult(BaseModel):
    """What a parent's run is shown of one child. Every text in it is model
    output or was written by a model: untrusted data, to be delimited."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: str
    agent_id: str
    # Which of the parent's runs delegated it, from 1. 0: not known (the
    # stored row is unreadable).
    parent_run: int = Field(ge=0)
    status: ChildStatus
    # What the child was asked: the parent's own earlier words.
    objective: str = ""
    # The child's answer, for one that completed. Never an error message:
    # a child that failed is shown by its status and the harness's code.
    result: str | None = None
    error_code: str = ""
    # The check of this child's answer, where the delegating agent has a
    # verifier (slice 3). None: nothing checked it.
    verification: Verification | None = None
    # True: this is not a child of the run's task. It is the work the run
    # is asked to check, and the run is a verifier's.
    to_check: bool = False
    # For work to check only: the token of this check, which the verifier's
    # verdict line must carry (``memory.verification``). The harness's own,
    # never a text: it is stated in the frame, outside every delimiter.
    verdict_token: str = Field(default="", pattern=r"^([0-9a-f]{16})?$")
    # Not 0: this answer and the others of the same task that carry this
    # number were given to the same request and do not agree (slice 4,
    # section 18 of the ADR, :mod:`vanthor.memory.conflicts`). The harness
    # found that by comparing texts. It chose none of them.
    conflict: int = Field(default=0, ge=0)
    # ``answers``: the answers differ. ``verdicts``: the answers are the
    # same text, and one was accepted by its check and another rejected.
    conflict_kind: Literal["", "answers", "verdicts"] = ""
    # For work to check only. ``change``: the work is a change to files,
    # and what is to be judged is not the worker's own answer but two texts
    # the harness put together: ``objective`` is the requirement a person
    # approved, and ``result`` a diff the harness made of the files that
    # were written. Both are shown whole, as they were handed in: whoever
    # builds such a result has cleaned them of secrets and held them to a
    # bound, and nothing here cuts them (a cut diff is not the diff).
    kind: Literal["answer", "change"] = "answer"
    # For a change only: how many of the changed files the diff shows, and
    # how many there are. The harness's own numbers, stated in the frame
    # outside every delimiter. Fewer shown than there are: the verifier is
    # told that it judges a part.
    parts_shown: int = Field(default=0, ge=0)
    parts_total: int = Field(default=0, ge=0)


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - len(CUT_MARK)] + CUT_MARK


def prepared(
    results: Iterable[DelegatedResult], clean: Callable[[str], str]
) -> tuple[DelegatedResult, ...]:
    """``results`` as a model may be shown them: each text cleaned with
    ``clean`` (the workspace's redaction, handed in: ``memory`` does not
    import ``security``) and only then cut to its bound."""
    return tuple(
        result.model_copy(
            update={
                "objective": _cut(clean(result.objective), MAX_SHOWN_OBJECTIVE_CHARS),
                "result": (
                    None
                    if result.result is None
                    else _cut(clean(result.result), MAX_DELEGATED_RESULT_CHARS)
                ),
                "error_code": result.error_code[:64],
                "verification": (
                    None
                    if result.verification is None
                    else result.verification.model_copy(
                        update={
                            "reason": _cut(
                                clean(result.verification.reason), MAX_VERDICT_REASON_CHARS
                            )
                        }
                    )
                ),
            }
        )
        for result in results
    )
