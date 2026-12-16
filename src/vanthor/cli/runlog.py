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
nothing here raises. A write the database refuses is tried again later, and
what could not be written by the end is counted, said in the log's own last
row, and reported by the worker.

**A write that failed is not tried again at once.** Each attempt waits up to
:data:`LOG_BUSY_TIMEOUT_SECONDS` for the database, on the run's own time. A
database that stays locked would cost a run that second before every model
call and tool call. So after a failure the sink leaves out its write points
for a while (:data:`RETRY_PAUSES_SECONDS`, longer each time in a row), keeps
the events in memory, and always tries once more when the run ends.

**One refused row does not cost the rest.** The store writes the rows it
can and names the ones it left out (a sequence number that was already in
the log). Those are counted as lost and the others are stored.

:class:`CleanedSink` is the other thing here: what a background run writes
with ``--events-file`` and to the console goes through the same cleaning
(not the cutting), so that the file next to the database holds no secret
the database refused.

**When it writes.** Not once per event and not once per run. Events wait in
memory and are written before each step that can take long or have an
effect (a model call, a tool call), after each tool result and at the end.
A worker that dies leaves the log up to the step it died in, which is the
part anyone wants to read.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path

from vanthor.core.errors import StorageError
from vanthor.memory.agents import Claim
from vanthor.memory.runlog import (
    LOG_CUT,
    MAX_RUN_CHARS,
    MAX_RUN_EVENTS,
    Clean,
    EventRow,
    RowsRefused,
    RunLog,
    StoredEvent,
    cleaned_data,
    stored_data,
)
from vanthor.memory.sqlite_runlog import SQLiteRunLog
from vanthor.memory.store import Scope
from vanthor.observability.events import (
    Event,
    EventSink,
    EventType,
    Undelivered,
    event_file_problem,
    render,
)
from vanthor.security.secrets import redactor

# A log write waits this long for the database and no longer: it happens on
# the run's own time, and what it could not write it tries again later.
LOG_BUSY_TIMEOUT_SECONDS = 1.0
# How many events may wait for a write that keeps failing.
MAX_WAITING = 500
# After a write that failed, the write points of this long are left out: the
# first pause after one failure, the next after two in a row, and the last
# one from then on. A write that succeeds starts over.
RETRY_PAUSES_SECONDS = (2.0, 5.0, 15.0, 30.0)
# The events that end a run. One place in a run's log is kept for the one
# that does: a log that was cut still says how its run ended.
_ENDINGS = frozenset({EventType.EXECUTION_COMPLETED, EventType.EXECUTION_FAILED})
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


# What the sinks outside the database are called when one of them did not
# get an event (Phase 1, B08): in the JSON summary and in what is said.
CONSOLE = "console"
EVENTS_FILE = "events_file"


def events_file_refusal(path: Path) -> str | None:
    """Why a command must not start with ``--events-file PATH``, in words
    for a person, or None when the file can be appended to. Asked before
    anything is opened, built or claimed: see
    :func:`vanthor.observability.events.event_file_problem`."""
    problem = event_file_problem(path)
    if problem is None:
        return None
    return f"--events-file {path} can't be written ({problem})"


def loss_lines(lost: Iterable[Undelivered], whose: str, events_file: Path | None) -> list[str]:
    """One sentence per sink that did not get every event of ``whose``
    ("this run", "task tsk_..."): how many, where they were going, and the
    reason of the first. Without a full stop: the caller says what follows
    from it."""
    lines = []
    for entry in lost:
        if entry.sink == EVENTS_FILE and events_file is not None:
            where = f"written to --events-file {events_file}"
        elif entry.sink == CONSOLE:
            where = "printed"
        else:
            where = f"delivered to {entry.sink}"
        lines.append(f"{entry.events} event(s) of {whose} were not {where} ({entry.error})")
    return lines


def read_log(path: Path) -> SQLiteRunLog:
    """The run log, for ``agents log``: it migrates nothing and can't append."""
    return SQLiteRunLog(path, read_only=True)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class CleanedSink:
    """Hands each event on to ``inner`` with its data cleaned of secrets.

    For what a background run writes outside the database: its
    ``--events-file`` and its console lines (which cron mails, or a service
    manager keeps). The stored log refuses a secret, and a file next to it
    that held the same events raw would make that pointless. The cleaning
    is the stored log's (:func:`vanthor.memory.runlog.cleaned_data`: every
    string, every key, a number made of a secret's digits, then the whole
    once more), without the cutting: how long a line of a file may be is
    its reader's business.

    Retain delta positions and iteration numbers, never the text. A
    credential can span any number of deltas (ADR-0028).
    """

    def __init__(self, inner: EventSink, secrets: Callable[[], frozenset[str]]) -> None:
        self._inner = inner
        self._secrets = secrets
        self._known: frozenset[str] | None = None
        self._clean: Clean = redactor(())

    def handle(self, event: Event) -> None:
        values = self._secrets()
        if values != self._known:
            self._known, self._clean = values, redactor(values)
        payload = event.model_dump(mode="json")["data"]
        if event.type is EventType.MODEL_DELTA:
            payload.pop("text", None)
        data = cleaned_data(payload, self._clean)
        self._inner.handle(event.model_copy(update={"data": data}))


class RunLogSink:
    """Stores the events of one claimed task's run, cleaned of secrets.

    ``secrets`` is asked for the values to remove each time an event is
    about to be stored, so that a value is not kept here between events.
    ``clock`` stamps the log's own last row, and ``monotonic`` measures the
    pause after a write that failed: both are handed in so that a test does
    not have to wait.
    """

    def __init__(
        self,
        log: RunLog,
        scope: Scope,
        claim: Claim,
        secrets: Callable[[], frozenset[str]],
        *,
        clock: Callable[[], datetime] = _utc_now,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._log = log
        self._scope = scope
        self._claim = claim
        self._secrets = secrets
        self._clock = clock
        self._monotonic = monotonic
        self._known: frozenset[str] | None = None
        self._clean: Clean = redactor(())
        self._waiting: list[EventRow] = []
        self._events = 0
        self._chars = 0
        self._last = -1
        self._ended = False
        # Events past the bound of one run, and events that could not be
        # written or prepared.
        self.left_out = 0
        self.lost = 0
        self._error = ""
        # True: the claim is not this worker's any more. Nothing is written.
        self._refused = False
        # Writes that failed in a row, and when the next one may be tried.
        self._failures = 0
        self._not_before = 0.0

    @property
    def refused(self) -> bool:
        """True: the store said the claim is not this worker's any more, and
        nothing was stored from then on. Whatever this run published after
        that is not in its log."""
        return self._refused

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
        # The last place of a run's log is kept for the event that ends the
        # run, and that one is stored whatever the text before it came to.
        ending = event.type in _ENDINGS and not self._ended
        if not ending and (
            self._events >= MAX_RUN_EVENTS - (0 if self._ended else 1)
            or self._chars >= MAX_RUN_CHARS
        ):
            self.left_out += 1
            return
        data = event.model_dump(mode="json")["data"]
        if event.type is EventType.EXECUTION_CREATED:
            # What ties this log to the audit records of the same run.
            data = {**data, "execution_id": event.execution_id}
        # Cleaned, then cut, in that order, by one function.
        text, cut = stored_data(data, self._cleaner())
        self._ended = self._ended or ending
        self._events += 1
        self._chars += len(text)
        self._waiting.append(
            EventRow(
                seq=event.sequence, at=event.timestamp, type=event.type.value, data=text, cut=cut
            )
        )
        if event.type in _WRITE_AT:
            self._write()

    def _write(self, *, final: bool = False) -> None:
        """Write what is waiting. Not while the pause after a failed write
        lasts, unless this is the run's last chance (``final``)."""
        if not self._waiting or self._refused:
            return
        if not final and self._failures and self._monotonic() < self._not_before:
            self._trim()
            return
        try:
            accepted = self._log.append(
                self._scope,
                self._claim.task.id,
                self._claim.run,
                self._claim.lease_token,
                self._waiting,
            )
        except RowsRefused as exc:
            # The store wrote the rows it could. The ones it names are not
            # in the log, and trying them again would end the same way.
            self._error = exc.message
            self.lost += len(exc.refused)
            self._failures = 0
            self._waiting.clear()
            return
        except StorageError as exc:
            self._error = exc.message
            pause = RETRY_PAUSES_SECONDS[min(self._failures, len(RETRY_PAUSES_SECONDS) - 1)]
            self._failures += 1
            self._not_before = self._monotonic() + pause
            self._trim()
            return
        self._failures = 0
        if not accepted:
            self._refused = True
        self._waiting.clear()

    def _trim(self) -> None:
        """Keep the newest of what waits for a write that keeps failing."""
        extra = len(self._waiting) - MAX_WAITING
        if extra > 0:
            del self._waiting[:extra]
            self.lost += extra

    def close(self) -> str | None:
        """Write what is waiting, and the log's own last row if the log is
        not whole. Always tried, whatever failed before: this is the last
        chance. Returns what a person should be told, or None."""
        try:
            self._write(final=True)
            self.lost += len(self._waiting)
            self._waiting.clear()
            if self._refused or not (self.left_out or self.lost):
                return None
            note = {"left_out": self.left_out, "lost": self.lost}
            self._waiting.append(
                EventRow(
                    seq=self._last + 1,
                    # When this row is written, which is when the log ended:
                    # not when the task was claimed.
                    at=self._clock(),
                    type=LOG_CUT,
                    data=json.dumps(note, sort_keys=True, separators=(",", ":")),
                    cut=True,
                )
            )
            self._write(final=True)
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
