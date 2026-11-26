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
            }
        )
        for result in results
    )
