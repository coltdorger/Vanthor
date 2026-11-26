"""Storing what a background run published (ADR-0020, slice 3).

:class:`RunLogSink` is one more sink on a background run's event bus, next
to the console and ``--events-file``. It writes the run's events to the
database, so that ``vanthor agents log TASK`` can show afterwards what a run
did that nobody watched.

This is where the two halves of "never store a secret" meet. The store
(:mod:`vanthor.memory.runlog`) cleans every text with a function it is
handed and only then cuts it. The function is the secrets broker's redaction
(:func:`vanthor.security.secrets.redactor`), over every secret the workspace
could hand to a tool and the harness's own credentials. ``memory`` and
``security`` don't know each other, so the CLI brings them together, here
and nowhere else.

**A sink must never break a run**, and a log line is not worth a run. So
nothing here raises. A write the database refuses is tried again with the
next one, and what could not be written by the end is counted, said in the
log's own last row, and reported by the worker.

**When it writes.** Not once per event and not once per run. Events wait in
memory and are written before each step that can take long or have an
effect (a model call, a tool call), after each tool result and at the end.
A worker that dies leaves the log up to the step it died in, which is the
part anyone wants to read.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

from vanthor.core.errors import StorageError
from vanthor.memory.agents import Claim
from vanthor.memory.runlog import (
    LOG_CUT,
    MAX_RUN_CHARS,
    MAX_RUN_EVENTS,
    Clean,
    EventRow,
    RunLog,
    StoredEvent,
    stored_data,
)
from vanthor.memory.sqlite_runlog import SQLiteRunLog
from vanthor.memory.store import Scope
from vanthor.observability.events import Event, EventType, render
from vanthor.security.secrets import redactor

# A log write waits this long for the database and no longer: it happens on
# the run's own time, and what it could not write it tries again later.
LOG_BUSY_TIMEOUT_SECONDS = 1.0
# How many events may wait for a write that keeps failing.
MAX_WAITING = 500
# Written before a step that can take long or have an effect, after a tool's
# result, and at the end of the run.
_WRITE_AT = frozenset(
    {
        EventType.MODEL_INVOKED,
        EventType.POLICY_ALLOWED,
        EventType.TOOL_COMPLETED,
        EventType.TOOL_FAILED,
        EventType.EXECUTION_COMPLETED,
        EventType.EXECUTION_FAILED,
    }
)


def open_log(path: Path) -> SQLiteRunLog:
    """The one place the CLI chooses the run log backend."""
    return SQLiteRunLog(path, busy_timeout_seconds=LOG_BUSY_TIMEOUT_SECONDS)


class RunLogSink:
    """Stores the events of one claimed task's run, cleaned of secrets.

    ``secrets`` is asked for the values to remove each time an event is
    about to be stored, so that a value is not kept here between events.
    """

    def __init__(
        self, log: RunLog, scope: Scope, claim: Claim, secrets: Callable[[], frozenset[str]]
    ) -> None:
        self._log = log
        self._scope = scope
        self._claim = claim
        self._secrets = secrets
        self._known: frozenset[str] | None = None
        self._clean: Clean = redactor(())
        self._waiting: list[EventRow] = []
        self._events = 0
        self._chars = 0
        self._last = -1
        # Events past the bound of one run, and events that could not be
        # written or prepared.
        self.left_out = 0
        self.lost = 0
        self._error = ""
        # True: the claim is not this worker's any more. Nothing is written.
        self._refused = False

    def handle(self, event: Event) -> None:
        try:
            self._handle(event)
        except Exception as exc:
            # Whatever it is, it is this sink's problem and not the run's.
            self.lost += 1
            self._error = type(exc).__name__

    def _cleaner(self) -> Clean:
        values = self._secrets()
        if values != self._known:
            self._known, self._clean = values, redactor(values)
        return self._clean

    def _handle(self, event: Event) -> None:
        if event.type is EventType.MODEL_DELTA or self._refused:
            # A piece of streamed text: the whole text is in a later event.
            return
        self._last = max(self._last, event.sequence)
        if self._events >= MAX_RUN_EVENTS or self._chars >= MAX_RUN_CHARS:
            self.left_out += 1
            return
        data = event.model_dump(mode="json")["data"]
        if event.type is EventType.EXECUTION_CREATED:
            # What ties this log to the audit records of the same run.
            data = {**data, "execution_id": event.execution_id}
        # Cleaned, then cut, in that order, by one function.
        text, cut = stored_data(data, self._cleaner())
        self._events += 1
        self._chars += len(text)
        self._waiting.append(
            EventRow(
                seq=event.sequence, at=event.timestamp, type=event.type.value, data=text, cut=cut
            )
        )
        if event.type in _WRITE_AT:
            self._write()

    def _write(self) -> None:
        if not self._waiting or self._refused:
            return
        try:
            accepted = self._log.append(
                self._scope,
                self._claim.task.id,
                self._claim.run,
                self._claim.lease_token,
                self._waiting,
            )
        except StorageError as exc:
            self._error = exc.message
            extra = len(self._waiting) - MAX_WAITING
            if extra > 0:
                del self._waiting[:extra]
                self.lost += extra
            return
        if not accepted:
            self._refused = True
        self._waiting.clear()

    def close(self) -> str | None:
        """Write what is waiting, and the log's own last row if the log is
        not whole. Returns what a person should be told, or None."""
        try:
            self._write()
            self.lost += len(self._waiting)
            self._waiting.clear()
            if self._refused or not (self.left_out or self.lost):
                return None
            note = {"left_out": self.left_out, "lost": self.lost}
            self._waiting.append(
                EventRow(
                    seq=self._last + 1,
                    at=self._claim.task.updated_at,
                    type=LOG_CUT,
                    data=json.dumps(note, sort_keys=True, separators=(",", ":")),
                    cut=True,
                )
            )
            self._write()
            self._waiting.clear()
        except Exception as exc:
            self.lost += 1
            self._error = type(exc).__name__
        if not self.lost:
            return None
        return (
            f"the stored event log of run {self._claim.run} of task {self._claim.task.id} is "
            f"not complete: {self.lost} event(s) could not be written ({self._error})"
        )


def event_line(event: StoredEvent) -> str:
    """One line for a stored event, in the words the console uses for the
    same event while a run goes on. Untrusted text: the caller makes it safe
    for a terminal."""
    if event.type == LOG_CUT:
        left_out, lost = event.data.get("left_out", 0), event.data.get("lost", 0)
        return (
            f"[LOG] The log ends here and is not whole: {left_out} further event(s) were not "
            f"stored (one run's log holds at most {MAX_RUN_EVENTS} events), and {lost} could "
            "not be written"
        )
    line: str | None = None
    try:
        line = render(
            Event(
                type=EventType(event.type),
                execution_id=str(event.data.get("execution_id", "")),
                sequence=event.seq,
                timestamp=event.at,
                data=event.data,
            )
        )
    except Exception:
        # Data that was cut, or a type this version does not know: shown as
        # it is stored instead of not at all.
        line = None
    if line is None:
        line = f"[{event.type}] {json.dumps(event.data, sort_keys=True)}"
    return f"{line}  [cut]" if event.cut else line
