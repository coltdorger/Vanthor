"""Recurring schedules: when an agent's task is queued by itself (ADR-0020, slice 2).

A *schedule* is a stored instruction: "queue this objective for this agent,
at these moments". Nothing wakes up when a moment comes. VANTHOR has no
daemon, so a schedule is data, and the worker (``vanthor agents run-due`` or
``vanthor agents work``) turns the firings that have become due into ordinary
tasks each time it looks. From there a scheduled task is a task like any
other: claimed under a lease, run under the agent's limits, the workspace
policy, the budget and the stop file.

**The syntax is two forms, both a fixed period.**

* ``every 15m`` (also ``h`` and ``d``): every 15 minutes, on the grid that
  starts at 1970-01-01 00:00 UTC. So ``every 15m`` fires at :00, :15, :30
  and :45, and ``every 1d`` at midnight UTC, whenever the schedule was
  created. A schedule's moments are a function of its text alone.
* ``daily 06:30``: once a day at that time, **in UTC**.

Both are "a period and an offset into it", which is all the arithmetic this
module has (:class:`ScheduleSpec`). Cron syntax was not built: five fields,
lists, ranges and steps are a parser to get wrong, and nothing here needs
them yet. Local time was not built either: it needs a time-zone database
(a new dependency on Windows) and an answer for the hour that a clock change
skips or repeats. Both are the founder's to ask for (ADR-0020, decisions 15
and 16).

**A firing becomes exactly one task.** The store materialises firings under
the database's write lock, and moves the schedule's next moment forward in
the same transaction that inserts the task and its audit record. A second
worker finds the moment already moved. A unique index on
(schedule, moment) is the second line: even a bug in that logic could not
insert two tasks for one firing.

**Missed firings are not caught up one by one.** If the machine was off for
three days, a daily schedule queues *one* task when a worker next looks, not
three, and says in the audit record how many firings it left out. The policy
is stored with each schedule (``missed``), and ``once`` is the only one there
is so far: storing it is what lets another be chosen per schedule later
without guessing what the existing ones meant.

**A schedule never queues behind itself.** While the task of its previous
firing is still queued or running, nothing is fired: the moment stays due,
and is handled as a missed firing once that task is over. Without this a
slow or blocked agent would collect one task per period.

**One schedule that can't be fired does not stop the others.** A worker's
look handles each schedule on its own (:class:`Look`): a stored row that
does not parse, or a write the database refuses, becomes a
:class:`ScheduleNotice` for that schedule, and the look goes on.

**A schedule does not fail forever.** The store counts the tasks of a
schedule that failed one after the other, and switches the schedule off
after :data:`MAX_CONSECUTIVE_FAILURES` of them. A person switches it on
again, which starts the count from nothing.

**A clock that was wrong does not strand a schedule.** A look that finds an
enabled schedule's next moment further away than one period (and
:data:`REALIGN_MARGIN_SECONDS`) puts it back on the grid, and says so.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol, Self, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator

from vanthor.memory.agents import MAX_ATTEMPTS, MAX_OBJECTIVE_CHARS, TaskRecord
from vanthor.memory.store import IDENTIFIER_PATTERN, Scope

ScheduleStatus = Literal["enabled", "disabled"]
# What happens when more than one firing has become due since the last look.
# ``once``: one task, for the latest of them. The only policy so far.
MissedPolicy = Literal["once"]

MINUTE, HOUR, DAY = 60, 3600, 86400
# A worker is started by cron at most once a minute, so a shorter period
# could not be kept anyway.
MIN_PERIOD_SECONDS = MINUTE
MAX_PERIOD_SECONDS = 366 * DAY
MAX_SPEC_CHARS = 32
# How many tasks of one schedule may fail one after the other before the
# schedule is switched off (ADR-0020, decision 23). A failed task is one
# that used up its attempts, was handed back too often, or was abandoned by
# its worker with none left: each has already been retried as often as the
# agent allows. Five of those in a row is not one bad night. For a daily
# schedule it is a working week of nothing but failures, for ``every 15m``
# a good hour. It bounds what a broken schedule can spend to five tasks'
# limits past the last success, where it was unbounded.
MAX_CONSECUTIVE_FAILURES = 5
# A schedule's next moment is never more than one period away: every write
# sets it to the first moment after "now". One that is further away than
# that was written while the clock was wrong (set ahead, corrected since).
# The margin is what an ordinary correction of a clock moves it by: a
# schedule is not realigned, and nothing is written to the audit log,
# because NTP took a few seconds back.
REALIGN_MARGIN_SECONDS = 5 * MINUTE
_UNITS = {"m": MINUTE, "h": HOUR, "d": DAY}
_EVERY = re.compile(r"every (\d{1,6})([mhd])")
_DAILY = re.compile(r"daily (\d{2}):(\d{2})(?: utc)?")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

SYNTAX_HELP = (
    '"every N" with a unit of m, h or d (for example "every 15m"), or "daily HH:MM" '
    '(a time in UTC, for example "daily 06:30")'
)


class ScheduleSyntaxError(ValueError):
    """The text is not a schedule this module knows."""


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ScheduleSpec(_Frozen):
    """When a schedule fires: every ``period_seconds``, ``offset_seconds``
    after each multiple of the period since 1970-01-01 00:00 UTC.

    Both forms of the syntax are this. ``every 15m`` is a period of 900 and
    an offset of 0. ``daily 06:30`` is a period of a day and an offset of
    six and a half hours. A day in UTC always has 86400 seconds (leap
    seconds are not counted by any clock Python reads), so there is no
    calendar in here at all, and so no month lengths and no clock changes.
    """

    period_seconds: int = Field(ge=MIN_PERIOD_SECONDS, le=MAX_PERIOD_SECONDS)
    offset_seconds: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.offset_seconds >= self.period_seconds:
            raise ValueError("a schedule's offset must be shorter than its period")
        if self.period_seconds % MINUTE or self.offset_seconds % MINUTE:
            raise ValueError("a schedule is in whole minutes")
        if self.offset_seconds and self.period_seconds != DAY:
            raise ValueError("only a daily schedule has a time of day")
        return self

    @property
    def text(self) -> str:
        """The one spelling of this schedule. What is stored and shown."""
        if self.offset_seconds or self.period_seconds == DAY:
            hours, minutes = divmod(self.offset_seconds // MINUTE, 60)
            return f"daily {hours:02d}:{minutes:02d}"
        for unit, seconds in (("d", DAY), ("h", HOUR)):
            if self.period_seconds % seconds == 0:
                return f"every {self.period_seconds // seconds}{unit}"
        return f"every {self.period_seconds // MINUTE}m"

    def describe(self) -> str:
        """The schedule in words, with the time zone said out loud."""
        if self.text.startswith("daily"):
            return f"{self.text} UTC"
        return f"{self.text} (on the UTC grid: every multiple of it since 1970-01-01 00:00 UTC)"

    def latest(self, moment: datetime) -> datetime:
        """The last firing at or before ``moment``."""
        # Whole seconds, counted with integers: no rounding at any distance.
        elapsed = (moment - _EPOCH) // timedelta(seconds=1) - self.offset_seconds
        periods = elapsed // self.period_seconds
        return _EPOCH + timedelta(seconds=periods * self.period_seconds + self.offset_seconds)

    def following(self, moment: datetime) -> datetime:
        """The first firing strictly after ``moment``."""
        return self.latest(moment) + timedelta(seconds=self.period_seconds)

    def at_or_after(self, moment: datetime) -> datetime:
        """The first firing at or after ``moment``."""
        latest = self.latest(moment)
        return latest if latest == moment else latest + timedelta(seconds=self.period_seconds)


def parse_schedule(text: str) -> ScheduleSpec:
    """Read ``every 15m`` or ``daily 06:30``. Case and spacing don't matter.

    Raises :class:`ScheduleSyntaxError` with a message a person can act on.
    """
    if len(text) > MAX_SPEC_CHARS:
        raise ScheduleSyntaxError(f"a schedule is {SYNTAX_HELP}")
    words = " ".join(text.lower().split())
    every = _EVERY.fullmatch(words)
    if every is not None:
        seconds = int(every.group(1)) * _UNITS[every.group(2)]
        if not MIN_PERIOD_SECONDS <= seconds <= MAX_PERIOD_SECONDS:
            raise ScheduleSyntaxError("a schedule's period must be between 1 minute and 366 days")
        if seconds == DAY:
            # One spelling for one schedule: this is "daily 00:00".
            return ScheduleSpec(period_seconds=DAY)
        return ScheduleSpec(period_seconds=seconds)
    daily = _DAILY.fullmatch(words)
    if daily is not None:
        hours, minutes = int(daily.group(1)), int(daily.group(2))
        if hours > 23 or minutes > 59:
            raise ScheduleSyntaxError("a daily time is HH:MM, from 00:00 to 23:59, in UTC")
        return ScheduleSpec(period_seconds=DAY, offset_seconds=hours * HOUR + minutes * MINUTE)
    raise ScheduleSyntaxError(f"a schedule is {SYNTAX_HELP}")


class Due(_Frozen):
    """What a schedule owes at one moment: which firing, and how many before
    it went by without a task."""

    # The firing a task would be for: the latest one that has become due.
    scheduled_for: datetime
    # Firings before that one that were due as well and get no task.
    missed: int = Field(ge=0)
    # When the schedule is next due after this.
    next_fire_at: datetime


def due_at(spec: ScheduleSpec, next_fire_at: datetime, now: datetime) -> Due | None:
    """What is owed at ``now`` by a schedule whose next moment is
    ``next_fire_at``. None while that moment has not come.

    ``next_fire_at`` is normally on the schedule's grid. It is off the grid
    for a schedule that was told to fire once straight away: that firing is
    for the stored moment itself, and the grid takes over after it.
    """
    if next_fire_at > now:
        return None
    first = spec.at_or_after(next_fire_at)
    latest = spec.latest(now)
    if latest < first:
        # Only the off-grid moment is due: no firing of the grid went by.
        return Due(scheduled_for=next_fire_at, missed=0, next_fire_at=spec.following(now))
    behind = int((latest - first).total_seconds()) // spec.period_seconds
    # An off-grid moment that was overtaken by the grid counts as missed too.
    extra = 1 if first != next_fire_at else 0
    return Due(scheduled_for=latest, missed=behind + extra, next_fire_at=spec.following(now))


class ScheduleRecord(_Frozen):
    """One stored schedule. Like an agent, it is never removed: the tasks it
    queued name it. ``disable`` is the off switch."""

    id: str = Field(pattern=IDENTIFIER_PATTERN)
    scope: Scope
    agent_id: str
    spec: ScheduleSpec
    objective: str = Field(min_length=1, max_length=MAX_OBJECTIVE_CHARS)
    status: ScheduleStatus
    missed: MissedPolicy = "once"
    # Attempts of each task it queues. None: the agent's.
    max_attempts: int | None = Field(default=None, ge=1, le=MAX_ATTEMPTS)
    # The next moment a task is owed. Moved forward by every firing.
    next_fire_at: datetime
    # The firing that last got a task, and that task.
    last_fired_at: datetime | None = None
    last_task_id: str = ""
    # Tasks queued, and firings that went by without one.
    fired: int = Field(default=0, ge=0)
    passed_over: int = Field(default=0, ge=0)
    # Its tasks that failed one after the other, up to now. A task that
    # completes starts the count again, and so does a person who enables or
    # changes the schedule.
    consecutive_failures: int = Field(default=0, ge=0)
    # The last task whose ending has been counted, so that none counts twice.
    counted_task_id: str = ""
    # Why the harness switched it off, in the harness's own words. Empty for
    # a schedule a person disabled, and for one that is enabled.
    disabled_reason: str = ""
    revision: str
    created_at: datetime
    updated_at: datetime


class Firing(_Frozen):
    """What became of one schedule when a worker looked."""

    schedule_id: str
    agent_id: str
    scheduled_for: datetime
    # Firings that went by without a task of their own.
    missed: int = Field(default=0, ge=0)
    task: TaskRecord


class InvalidSchedule(_Frozen):
    """A stored row that is not a schedule this code can use: its timing
    does not parse, or a field holds something no command wrote.

    It is never fired and never guessed at. It can still be shown, so that
    a person finds it, and switched off by its ID, so that a worker stops
    reporting it. Every text in here is as stored, cut to a length that can
    be printed: treat it as untrusted.
    """

    id: str
    agent_id: str
    when: str
    status: str
    objective: str


NoticeKind = Literal["failed", "realigned", "auto_disabled"]


class ScheduleNotice(_Frozen):
    """Something a look has to tell a person about one schedule.

    * ``failed``: the schedule could not be handled in this look. Nothing
      was written for it, and the other schedules were handled.
    * ``realigned``: its next moment was further away than its timing can
      explain (a clock that was wrong), and was put back on the grid.
    * ``auto_disabled``: too many of its tasks failed in a row, and it was
      switched off.

    ``message`` is the harness's words and never a stored text.
    """

    schedule_id: str
    kind: NoticeKind
    message: str


class Look(_Frozen):
    """What one look of a worker did to the schedules: the tasks it queued,
    and what it has to report."""

    firings: tuple[Firing, ...] = ()
    notices: tuple[ScheduleNotice, ...] = ()


@runtime_checkable
class ScheduleStore(Protocol):
    """Stored schedules, isolated by scope. Created and changed only by a
    person's commands, fired only by the worker. Every change and every
    firing is written with its audit record in one transaction.

    Every method raises :class:`~vanthor.core.errors.StorageError` when the
    storage fails or the change can't be made.
    """

    def get_schedule(self, scope: Scope, schedule_id: str) -> ScheduleRecord | None: ...

    def list_schedules(
        self, scope: Scope, *, agent_id: str | None = None
    ) -> tuple[ScheduleRecord, ...]: ...

    def list_stored(
        self, scope: Scope, *, agent_id: str | None = None
    ) -> tuple[ScheduleRecord | InvalidSchedule, ...]:
        """Every stored row, also the ones that are not valid. For showing:
        ``list_schedules`` and ``get_schedule`` raise for a row like that."""
        ...

    def create_schedule(
        self,
        scope: Scope,
        schedule_id: str,
        *,
        agent_id: str,
        spec: ScheduleSpec,
        objective: str,
        max_attempts: int | None = None,
        start_now: bool = False,
        actor: str,
        confirmation: str,
        digest_key: bytes | None = None,
    ) -> ScheduleRecord:
        """Store a new schedule, enabled. Its first firing is the next
        moment of its grid, or the next look of a worker with ``start_now``.
        With ``digest_key`` the audit record holds a keyed digest of the
        objective, and a plain SHA-256 without."""
        ...

    def update_schedule(
        self,
        scope: Scope,
        schedule_id: str,
        *,
        expected_revision: str,
        spec: ScheduleSpec | None = None,
        objective: str | None = None,
        max_attempts: int | None = None,
        status: ScheduleStatus | None = None,
        actor: str,
        confirmation: str,
        digest_key: bytes | None = None,
    ) -> ScheduleRecord:
        """Change a schedule, if it is still the one the caller looked at.
        A new timing, and enabling, start from the next moment of the grid:
        what went by while it was different or off is not owed. A schedule
        that is enabled afterwards starts with no failures counted."""
        ...

    def disable_schedule(
        self, scope: Scope, schedule_id: str, *, actor: str, digest_key: bytes | None = None
    ) -> bool:
        """Switch a schedule off by its ID alone, also one whose row is not
        valid. False if it was off already. Only ever takes away, so it asks
        for no revision and no confirmation."""
        ...

    def fire_due(self, scope: Scope, *, agent_id: str | None = None) -> Look:
        """Queue one task for every enabled schedule of an enabled agent
        whose moment has come, and move each on. At most one task per
        schedule per call, and none while its previous task is unfinished.

        Each schedule is handled on its own: one that can't be is a notice,
        and the rest are still fired. The same look counts how each
        schedule's last task ended, switches off a schedule whose tasks keep
        failing, and realigns one that a wrong clock stranded."""
        ...
