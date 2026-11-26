"""The stored event log of a background run (ADR-0020, slice 3).

A run publishes events while it goes on (:mod:`vanthor.observability.events`).
At a terminal they scroll by, and ``--events-file`` writes them to a file if
someone thought of it beforehand. A background run has nobody watching and,
usually, no such file. So the worker stores what each run published, and
``vanthor agents log TASK`` reads it afterwards.

**It is a log to read, not the audit record.** The audit log
(:mod:`vanthor.memory.audit`) is the record of what was decided: append-only,
hash-chained, free of content, never shortened. This log is the opposite on
each count, on purpose. It holds content, because "what did the tool say" is
the question it exists to answer. It has no chain: nothing here shows that a
row was not changed. And its rows can be removed (retention is slice 4),
because content is exactly what a person may one day want gone. Nothing may
be concluded from this log about what was *allowed*. That is the audit
log's to say, and a run writes both.

**What is kept.** Every event of the run except the pieces of streamed text
(``model.delta``: the same text arrives whole in a later event). Each event
keeps its type, its time and its data, after two steps that are one function
here so that their order can't be got wrong (:func:`stored_data`):

1. **Cleaning.** The caller hands in a function that removes secrets from a
   text. It is applied to every string in the event's data, to the keys too,
   and to a number whose digits it would change. Then the finished JSON is
   checked once more as a whole: if cleaning would still change it, the
   event's data is not stored at all.
2. **Cutting.** Only then is a long string cut, and an event that is still
   too large is stored without its data. A text that was cut first could end
   in the first half of a secret, which nothing would recognise.

This module can't remove a secret itself: it imports nothing but ``core``,
and which strings are secrets is the secrets broker's knowledge. The worker
brings the two together (``cli/runlog.py``), and nothing else writes here.

**Size.** One string is at most :data:`MAX_VALUE_CHARS` characters, one
event :data:`MAX_EVENT_CHARS`, one run :data:`MAX_RUN_EVENTS` events and
:data:`MAX_RUN_CHARS` characters. Past the last two, a run's further events
are counted and not stored, and the log's own last row says how many
(:data:`LOG_CUT`).

**Only the worker that holds the task writes its log.** A write names the
claim's lease token, like every other write of a worker. One whose lease was
taken back writes nothing more.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from vanthor.memory.store import Scope

# One string of an event's data, after cleaning.
MAX_VALUE_CHARS = 2_000
MAX_KEY_CHARS = 200
# One event's data, as the JSON text that is stored.
MAX_EVENT_CHARS = 8_000
# One run. The largest run an agent can be given (100 model calls, 500 tool
# calls) publishes a few thousand events, most of them a line each: such a
# run is cut, an ordinary one is far below either number.
MAX_RUN_EVENTS = 2_000
MAX_RUN_CHARS = 1_000_000
# How deep a value may nest before what is below is left out.
MAX_DEPTH = 8
EVENT_TYPE_PATTERN = r"^[a-z][a-z_]*(\.[a-z][a-z_]*)+$"
# The log's own row, written last when a run's events did not all fit, or
# could not all be written.
LOG_CUT = "log.cut"
# What stands in for a number that cleaning would have changed.
WITHHELD_NUMBER = "[number removed]"

# Removes secrets from a text. Handed in by the caller.
Clean = Callable[[str], str]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class EventRow(_Frozen):
    """One event as it is written: cleaned and cut by :func:`stored_data`."""

    seq: int = Field(ge=0)
    at: datetime
    type: str = Field(pattern=EVENT_TYPE_PATTERN, max_length=64)
    # The event's data as JSON text.
    data: str = Field(min_length=2, max_length=MAX_EVENT_CHARS)
    # True: something of the data was cut or left out.
    cut: bool = False


class StoredEvent(_Frozen):
    """One event as it is read back."""

    task_id: str
    run: int = Field(ge=1)
    seq: int = Field(ge=0)
    at: datetime
    type: str
    data: dict[str, Any]
    cut: bool = False


class InvalidEvent(_Frozen):
    """A stored row that is not an event this code can read. It is shown as
    that, and the rows around it are still shown."""

    task_id: str
    run: int
    seq: int


def stored_data(data: Mapping[str, Any], clean: Clean) -> tuple[str, bool]:
    """``data`` as the JSON text to store, and whether anything was cut.

    Cleaned first, cut second: see the module docstring. The result is at
    most :data:`MAX_EVENT_CHARS` long and is always a JSON object.
    """
    state = _State()
    text = _dump(_walk(dict(data), clean, state, 0))
    if clean(text) != text:
        # Something a cleaner recognises is still in the text that would be
        # stored: a secret spread over the structure in a way the walk did
        # not see. What can't be cleaned is not kept.
        return (
            _dump({"withheld": "a secret was still found in this event's data, so none is stored"}),
            True,
        )
    if len(text) > MAX_EVENT_CHARS:
        left_out = {"cut": f"this event's data was {len(text)} characters and is not stored"}
        return _dump(left_out), True
    return text, state.cut


class _State:
    cut = False


def _dump(value: object) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _text(value: str, clean: Clean, state: _State, limit: int) -> str:
    cleaned = clean(value)
    if len(cleaned) <= limit:
        return cleaned
    state.cut = True
    return f"{cleaned[:limit]} [cut: {len(cleaned) - limit} more characters]"


def _walk(value: object, clean: Clean, state: _State, depth: int) -> object:
    if isinstance(value, str):
        return _text(value, clean, state, MAX_VALUE_CHARS)
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int | float):
        # A secret that is all digits can travel as a number.
        written = _dump(value)
        if clean(written) != written:
            state.cut = True
            return WITHHELD_NUMBER
        return value
    if depth >= MAX_DEPTH:
        state.cut = True
        return "[cut: nested too deep]"
    if isinstance(value, Mapping):
        return {
            _text(str(key), clean, state, MAX_KEY_CHARS): _walk(item, clean, state, depth + 1)
            for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        return [_walk(item, clean, state, depth + 1) for item in value]
    # Not JSON: an event's data is plain JSON by the time it gets here, and
    # whatever is not is kept as its cleaned text.
    return _text(str(value), clean, state, MAX_VALUE_CHARS)


@runtime_checkable
class RunLog(Protocol):
    """The stored events of background runs, isolated by scope.

    Every method raises :class:`~vanthor.core.errors.StorageError` when the
    storage fails.
    """

    def append(
        self, scope: Scope, task_id: str, run: int, lease_token: str, rows: Sequence[EventRow]
    ) -> bool:
        """Add ``rows`` to the log of the task's run. False, and nothing is
        written, when the task is not running that run under ``lease_token``
        (any more). The rows must have been made by :func:`stored_data`."""
        ...

    def list_events(
        self, scope: Scope, task_id: str, *, run: int | None = None
    ) -> tuple[StoredEvent | InvalidEvent, ...]:
        """The stored events of a task's runs (or of one), in order."""
        ...
