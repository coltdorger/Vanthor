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
    ) -> ScheduleRecord:
        """Store a new schedule, enabled. Its first firing is the next
        moment of its grid, or the next look of a worker with ``start_now``."""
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
    ) -> ScheduleRecord:
        """Change a schedule, if it is still the one the caller looked at.
        A new timing, and enabling, start from the next moment of the grid:
        what went by while it was different or off is not owed."""
        ...

    def fire_due(self, scope: Scope, *, agent_id: str | None = None) -> tuple[Firing, ...]:
        """Queue one task for every enabled schedule of an enabled agent
        whose moment has come, and move each on. At most one task per
        schedule per call, and none while its previous task is unfinished."""
        ...
