"""Scheduling: the syntax, the arithmetic, and the store (ADR-0020, slice 2).

Every test here has its clock handed to it. Nothing sleeps and nothing reads
the time of day, so a firing is due exactly when the test says it is.
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from vanthor.core.errors import StorageError
from vanthor.memory import Scope, SQLiteSecurityStore
from vanthor.memory.agents import AgentConfig, Claim, TaskOutcome
from vanthor.memory.schedules import (
    DAY,
    MAX_CONSECUTIVE_FAILURES,
    Due,
    InvalidSchedule,
    Look,
    ScheduleSpec,
    ScheduleStore,
    ScheduleSyntaxError,
    due_at,
    parse_schedule,
)
from vanthor.memory.sqlite import LATEST_VERSION, MIGRATIONS
from vanthor.memory.sqlite_agents import SQLiteAgentStore, backoff_seconds
from vanthor.memory.sqlite_schedules import (
    SCHEDULE_ACTOR,
    SQLiteScheduleStore,
    has_schedule_table,
    objective_hash,
    objective_hmac,
)

SCOPE = Scope(user_id="local", workspace_id="alpha")
OTHER = Scope(user_id="local", workspace_id="beta")
# 12:07, so that the grid of every schedule used here is some way off.
START = datetime(2026, 11, 26, 12, 7, tzinfo=UTC)
ACTOR = "os:test"
# Text that can't be part of an ID, a digest or a number (see test_agent_store).
OBJECTIVE = "ZQX-objective-sentinel"


def at(hour: int, minute: int = 0, day: int = 26) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=UTC)


class Clock:
    def __init__(self, start: datetime = START) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)

    def set(self, moment: datetime) -> None:
        self.now = moment


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "data" / "vanthor.db"


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def agents(db: Path, clock: Clock) -> SQLiteAgentStore:
    return SQLiteAgentStore(db, clock=clock)


@pytest.fixture
def store(db: Path, clock: Clock, agents: SQLiteAgentStore) -> SQLiteScheduleStore:
    register(agents)
    return SQLiteScheduleStore(db, clock=clock)


def register(agents: SQLiteAgentStore, agent_id: str = "reporter", scope: Scope = SCOPE, **config):
    return agents.create_agent(
        scope,
        agent_id,
        AgentConfig.model_validate({"tools": ("calculator",), **config}),
        actor=ACTOR,
        confirmation="preapproved",
    )


def add(store: SQLiteScheduleStore, when: str = "every 15m", schedule_id: str = "tick", **options):
    options.setdefault("agent_id", "reporter")
    return store.create_schedule(
        SCOPE,
        schedule_id,
        spec=parse_schedule(when),
        objective=options.pop("objective", OBJECTIVE),
        actor=ACTOR,
        confirmation="preapproved",
        **options,
    )


def claim_next(agents: SQLiteAgentStore, worker: str = "wrk_a") -> Claim:
    due = agents.next_due(SCOPE)
    assert due is not None
    agent = agents.get_agent(SCOPE, due.agent_id)
    assert agent is not None
    claim = agents.claim(SCOPE, due.id, worker=worker, agent_revision=agent.revision)
    assert claim is not None
    return claim


def complete(agents: SQLiteAgentStore) -> str:
    claim = claim_next(agents)
    outcome = TaskOutcome(state="completed", execution_id="exe_1", result="done")
    assert agents.finish(SCOPE, claim.task.id, claim.lease_token, outcome).accepted
    return claim.task.id


def fail(agents: SQLiteAgentStore) -> str:
    """Run the next due task to a failure that uses up its only attempt."""
    claim = claim_next(agents)
    outcome = TaskOutcome(state="failed", execution_id="exe_1", error_code="max_iterations")
    assert agents.finish(SCOPE, claim.task.id, claim.lease_token, outcome).accepted
    return claim.task.id


def records(db: Path, scope: Scope = SCOPE):
    return list(SQLiteSecurityStore(db).list_records(scope, limit=200))


def agents_of(db: Path) -> SQLiteAgentStore:
    return SQLiteAgentStore(db)


def raw(db: Path, sql: str, *values: object) -> list[tuple]:
    connection = sqlite3.connect(db)
    try:
        rows = connection.execute(sql, values).fetchall()
        connection.commit()
        return rows
    finally:
        connection.close()


# ================================================================ the syntax
@pytest.mark.parametrize(
    ("text", "period", "offset", "canonical"),
    [
        ("every 15m", 900, 0, "every 15m"),
        ("every 1m", 60, 0, "every 1m"),
        ("  Every   90M ", 5400, 0, "every 90m"),
        ("every 60m", 3600, 0, "every 1h"),
        ("every 2h", 7200, 0, "every 2h"),
        ("every 48h", 2 * DAY, 0, "every 2d"),
        ("every 7d", 7 * DAY, 0, "every 7d"),
        ("every 366d", 366 * DAY, 0, "every 366d"),
        # One spelling for one schedule: a day is "daily 00:00".
        ("every 1d", DAY, 0, "daily 00:00"),
        ("every 24h", DAY, 0, "daily 00:00"),
        ("daily 00:00", DAY, 0, "daily 00:00"),
        ("daily 06:30", DAY, 23400, "daily 06:30"),
        ("DAILY 23:59 UTC", DAY, 86340, "daily 23:59"),
    ],
)
def test_a_schedule_is_read_and_has_one_spelling(text, period, offset, canonical):
    spec = parse_schedule(text)
    assert (spec.period_seconds, spec.offset_seconds, spec.text) == (period, offset, canonical)
    # What is stored is read back as the same schedule.
    assert parse_schedule(spec.text) == spec


@pytest.mark.parametrize(
    "text",
    [
        "",
        "every",
        "every 15",
        "every 15 m",
        "every 15s",
        "every 15w",
        "every 0m",
        "every -5m",
        "every 1.5h",
        "every 367d",
        "every 9999999m",
        "daily",
        "daily 6:30",
        "daily 24:00",
        "daily 12:60",
        "daily 06:30 CET",
        "daily 06:30 +01:00",
        "hourly",
        "*/15 * * * *",
        "every 15m; every 1m",
        "every 15m\nevery 1m",
        "every " + "1" * 40 + "m",
    ],
)
def test_what_is_not_a_schedule_is_refused_with_a_reason(text):
    with pytest.raises(ScheduleSyntaxError) as caught:
        parse_schedule(text)
    assert str(caught.value)


def test_a_spec_that_could_not_have_been_typed_is_refused_too():
    for fields in (
        {"period_seconds": 30},
        {"period_seconds": 90},
        {"period_seconds": 367 * DAY},
        {"period_seconds": 3600, "offset_seconds": 3600},
        {"period_seconds": 3600, "offset_seconds": 600},
        {"period_seconds": DAY, "offset_seconds": 61},
    ):
        with pytest.raises(ValidationError):
            ScheduleSpec.model_validate(fields)


def test_the_words_say_which_time_zone():
    assert parse_schedule("daily 06:30").describe() == "daily 06:30 UTC"
    assert "UTC grid" in parse_schedule("every 15m").describe()


# ================================================================ the arithmetic
def test_an_interval_is_on_the_grid_that_starts_at_the_epoch():
    spec = parse_schedule("every 15m")
    assert spec.latest(at(12, 7)) == at(12, 0)
    assert spec.latest(at(12, 15)) == at(12, 15)
    assert spec.following(at(12, 7)) == at(12, 15)
    assert spec.following(at(12, 15)) == at(12, 30)  # strictly after
    assert spec.at_or_after(at(12, 15)) == at(12, 15)
    assert spec.at_or_after(at(12, 16)) == at(12, 30)
    # A fraction of a second before a moment is still before it.
    almost = at(12, 15) - timedelta(microseconds=1)
    assert spec.latest(almost) == at(12, 0) and spec.following(almost) == at(12, 15)
    # A week is on the same grid: 1970-01-01 was a Thursday.
    assert parse_schedule("every 7d").latest(at(12, 7)) == at(0, 0)  # 2026-11-26, a Thursday
    assert at(0, 0).weekday() == 3


def test_a_daily_time_is_that_time_in_utc_whatever_zone_the_moment_is_given_in():
    spec = parse_schedule("daily 06:30")
    assert spec.latest(at(12, 7)) == at(6, 30)
    assert spec.latest(at(6, 29)) == at(6, 30, day=25)
    assert spec.following(at(6, 30)) == at(6, 30, day=27)
    from datetime import timezone

    berlin = datetime(2026, 11, 26, 7, 45, tzinfo=timezone(timedelta(hours=1)))  # 06:45 UTC
    assert spec.latest(berlin) == at(6, 30)


def test_what_a_schedule_owes():
    spec = parse_schedule("every 15m")
    # Not yet.
    assert due_at(spec, at(12, 15), at(12, 14)) is None
    # On time, and a little late: the one firing, nothing missed.
    assert due_at(spec, at(12, 15), at(12, 15)) == Due(
        scheduled_for=at(12, 15), missed=0, next_fire_at=at(12, 30)
    )
    assert due_at(spec, at(12, 15), at(12, 29)) == Due(
        scheduled_for=at(12, 15), missed=0, next_fire_at=at(12, 30)
    )
    # Three firings went by before the latest one: one task, three missed.
    assert due_at(spec, at(12, 15), at(13, 1)) == Due(
        scheduled_for=at(13, 0), missed=3, next_fire_at=at(13, 15)
    )
    # A schedule that starts now is due at a moment off the grid.
    assert due_at(spec, at(12, 7), at(12, 8)) == Due(
        scheduled_for=at(12, 7), missed=0, next_fire_at=at(12, 15)
    )
    # If the grid overtook that moment, it is one more missed firing.
    assert due_at(spec, at(12, 7), at(12, 31)) == Due(
        scheduled_for=at(12, 30), missed=2, next_fire_at=at(12, 45)
    )
    # The next moment is always after now: a schedule is due once per look.
    for minutes in range(0, 200, 7):
        now = at(12, 15) + timedelta(minutes=minutes)
        due = due_at(spec, at(12, 15), now)
        assert due is not None and due.next_fire_at > now >= due.scheduled_for


# ================================================================ storing
def test_the_store_is_a_schedule_store(store):
    assert isinstance(store, ScheduleStore)


def test_a_schedule_is_stored_enabled_with_its_first_moment_and_an_audit_record(store, db):
    created = add(store, "every 15m", max_attempts=3)
    assert created.status == "enabled" and created.missed == "once"
    assert created.next_fire_at == at(12, 15) and created.last_fired_at is None
    assert (created.fired, created.passed_over, created.max_attempts) == (0, 0, 3)
    assert store.get_schedule(SCOPE, "tick") == created
    assert store.list_schedules(SCOPE) == (created,)
    assert store.list_schedules(SCOPE, agent_id="nobody") == ()
    record = records(db)[-1]
    assert record.type == "schedule.created" and record.actor == ACTOR
    assert record.data == {
        "schedule": "tick",
        "agent": "reporter",
        "when": "every 15m",
        "status": "enabled",
        "missed": "once",
        "max_attempts": 3,
        "next_fire_at": "2026-11-26T12:15:00.000000+00:00",
        "objective_sha256": objective_hash(OBJECTIVE),
        "confirmation": "preapproved",
    }
    # The log is forever, so the objective is not in it. Its hash is.
    assert all(OBJECTIVE not in str(entry.model_dump()) for entry in records(db))


def test_a_daily_schedule_waits_for_its_time(store):
    assert add(store, "daily 06:30").next_fire_at == at(6, 30, day=27)
    assert add(store, "daily 18:00", "evening").next_fire_at == at(18, 0)


def test_what_cannot_be_a_schedule_is_refused_and_nothing_is_written(store, db):
    before = len(records(db))
    with pytest.raises(StorageError, match="schedule ID"):
        add(store, schedule_id="no spaces")
    with pytest.raises(StorageError, match="no agent nobody"):
        add(store, agent_id="nobody")
    with pytest.raises(StorageError, match="needs an objective"):
        add(store, objective="   ")
    with pytest.raises(StorageError, match="must fit"):
        add(store, objective="x" * 20_001)
    with pytest.raises(StorageError, match="1 to 10 attempts"):
        add(store, max_attempts=11)
    assert store.list_schedules(SCOPE) == () and len(records(db)) == before


def test_a_schedules_id_is_never_reused(store):
    add(store)
    with pytest.raises(StorageError, match="never reused"):
        add(store, "daily 06:00")


def test_schedules_of_another_workspace_do_not_exist_here(store, agents, clock):
    add(store)
    assert store.get_schedule(OTHER, "tick") is None and store.list_schedules(OTHER) == ()
    clock.set(at(12, 15))
    assert store.fire_due(OTHER).firings == ()
    assert agents.list_tasks(SCOPE) == ()
    # And the other workspace's agent of the same name gets none of it.
    register(agents, scope=OTHER)
    (fired,) = store.fire_due(SCOPE).firings
    assert agents.list_tasks(OTHER) == () and fired.task.scope == SCOPE


def test_a_stored_schedule_that_does_not_parse_is_an_error_not_a_guess(store, db, clock):
    add(store)
    clock.set(at(12, 15))
    raw(db, "UPDATE agent_schedules SET spec = 'every 15 parsecs'")
    with pytest.raises(StorageError, match="not valid"):
        store.get_schedule(SCOPE, "tick")
    # A look does not raise for it any more (that stopped every other
    # schedule of the workspace too). It still never guesses: nothing is
    # queued, the row is untouched, and the look says so.
    look = store.fire_due(SCOPE)
    assert look.firings == () and agents_of(db).list_tasks(SCOPE) == ()
    (notice,) = look.notices
    assert (notice.schedule_id, notice.kind) == ("tick", "failed")
    assert "not valid" in notice.message and "schedule disable tick" in notice.message
    assert raw(db, "SELECT spec, fired FROM agent_schedules") == [("every 15 parsecs", 0)]
    raw(db, "UPDATE agent_schedules SET spec = 'every 15m', missed = 'always'")
    with pytest.raises(StorageError, match="not valid"):
        store.list_schedules(SCOPE)


# ================================================================ one bad schedule
@pytest.mark.parametrize("stored", ["every 0m", "every 15 parsecs", "", "daily 25:00"])
def test_a_schedule_that_does_not_parse_does_not_stop_the_others(store, agents, db, clock, stored):
    """M1, trigger 1. One row that can't be read used to fail every look of
    the workspace, for every schedule, and every command that showed it."""
    add(store, schedule_id="bad")
    add(store, schedule_id="tick")
    raw(db, "UPDATE agent_schedules SET spec = ? WHERE id = 'bad'", stored)
    clock.set(at(12, 15))
    look = store.fire_due(SCOPE)
    (fired,) = look.firings
    assert fired.schedule_id == "tick" and fired.scheduled_for == at(12, 15)
    assert [(n.schedule_id, n.kind) for n in look.notices] == [("bad", "failed")]
    complete(agents)
    # Every later look is the same: the others fire, the bad one is said.
    clock.set(at(12, 30))
    look = store.fire_due(SCOPE)
    assert [f.schedule_id for f in look.firings] == ["tick"] and len(look.notices) == 1
    assert [task.schedule_id for task in agents.list_tasks(SCOPE)] == ["tick", "tick"]

    # It can be seen without an error ...
    bad, tick = store.list_stored(SCOPE)
    assert isinstance(bad, InvalidSchedule) and tick == store.get_schedule(SCOPE, "tick")
    assert (bad.id, bad.agent_id, bad.when, bad.status) == ("bad", "reporter", stored, "enabled")
    assert bad.objective == OBJECTIVE
    # ... and switched off by its ID alone, with a record that trusts nothing
    # of the row.
    assert store.disable_schedule(SCOPE, "bad", actor=ACTOR) is True
    record = records(db)[-1]
    assert record.type == "schedule.changed" and record.actor == ACTOR
    assert record.data == {
        "schedule": "bad",
        "status": "disabled",
        "valid": False,
        "confirmation": "not_required",
    }
    assert store.disable_schedule(SCOPE, "bad", actor=ACTOR) is False
    assert records(db)[-1] == record
    complete(agents)
    clock.set(at(12, 45))
    look = store.fire_due(SCOPE)
    assert len(look.firings) == 1 and look.notices == ()
    assert SQLiteSecurityStore(db).verify(SCOPE).ok


def test_disabling_by_id_records_a_valid_schedule_in_full_and_knows_what_is_not_there(
    store, db, clock
):
    created = add(store)
    with pytest.raises(StorageError, match="no schedule nosuch"):
        store.disable_schedule(SCOPE, "nosuch", actor=ACTOR)
    with pytest.raises(StorageError, match="no schedule tick"):
        store.disable_schedule(OTHER, "tick", actor=ACTOR)
    assert store.disable_schedule(SCOPE, "tick", actor=ACTOR) is True
    off = store.get_schedule(SCOPE, "tick")
    assert off is not None and off.status == "disabled" and off.revision != created.revision
    assert off.next_fire_at == created.next_fire_at
    record = records(db)[-1]
    assert record.type == "schedule.changed" and record.data["status"] == "disabled"
    assert record.data["confirmation"] == "not_required"
    assert (record.data["when"], record.data["agent"]) == ("every 15m", "reporter")
    # Handed no key, it records no digest: nothing about the objective changed.
    assert not any(name.startswith("objective") for name in record.data)
    clock.set(at(13, 0))
    assert store.fire_due(SCOPE) == Look()


def test_a_firing_that_already_has_its_task_counts_as_fired(store, agents, db, clock):
    """M1, trigger 2. The firing of 12:15 got its task. Then the clock was
    set back and the schedule switched off and on, which made 12:15 its next
    moment again. The unique index refused the second task at every look
    until the grid moved on, and every look failed with it."""
    add(store)
    clock.set(at(12, 16))
    (first,) = store.fire_due(SCOPE).firings
    assert first.scheduled_for == at(12, 15)
    complete(agents)
    clock.set(at(12, 5))
    assert store.disable_schedule(SCOPE, "tick", actor=ACTOR)
    off = store.get_schedule(SCOPE, "tick")
    assert off is not None
    on = store.update_schedule(
        SCOPE,
        "tick",
        expected_revision=off.revision,
        status="enabled",
        actor=ACTOR,
        confirmation="preapproved",
    )
    assert on.next_fire_at == at(12, 15)
    before = len(records(db))
    clock.set(at(12, 15))
    look = store.fire_due(SCOPE)
    # Already fired: no task, no error, no record. The schedule moved on.
    assert look.firings == () and look.notices == ()
    assert len(agents.list_tasks(SCOPE)) == 1 and len(records(db)) == before
    after = store.get_schedule(SCOPE, "tick")
    assert after is not None and after.next_fire_at == at(12, 30)
    assert (after.fired, after.last_task_id, after.status) == (1, first.task.id, "enabled")
    assert store.fire_due(SCOPE).firings == ()
    clock.set(at(12, 30))
    (second,) = store.fire_due(SCOPE).firings
    assert second.scheduled_for == at(12, 30) and second.missed == 0


def test_a_write_the_database_refuses_for_one_schedule_is_undone_for_that_one_only(
    store, agents, db, clock
):
    """Each schedule is a step of its own in the look's transaction: what
    was written for the one that failed is taken back, the rest is kept."""
    add(store, schedule_id="aaa")
    add(store, schedule_id="bad")
    add(store, schedule_id="zzz")
    raw(
        db,
        "CREATE TRIGGER refuse BEFORE INSERT ON agent_tasks WHEN NEW.schedule_id = 'bad' "
        "BEGIN SELECT RAISE(ABORT, 'refused by the test'); END",
    )
    clock.set(at(12, 15))
    look = store.fire_due(SCOPE)
    assert [f.schedule_id for f in look.firings] == ["aaa", "zzz"]
    (notice,) = look.notices
    assert (notice.schedule_id, notice.kind) == ("bad", "failed")
    assert "refused by the test" in notice.message
    bad = store.get_schedule(SCOPE, "bad")
    assert bad is not None and (bad.fired, bad.next_fire_at) == (0, at(12, 15))
    assert sorted(task.schedule_id for task in agents.list_tasks(SCOPE)) == ["aaa", "zzz"]
    # One record per task that exists, and a chain that still holds.
    assert [entry.type for entry in records(db)].count("task.enqueued") == 2
    assert SQLiteSecurityStore(db).verify(SCOPE).ok
    raw(db, "DROP TRIGGER refuse")
    (late,) = store.fire_due(SCOPE).firings
    assert late.schedule_id == "bad" and late.scheduled_for == at(12, 15)


# ================================================================ a wrong clock
def test_a_schedule_stranded_by_a_clock_that_was_ahead_is_realigned(store, agents, db, clock):
    """M2. A look under a clock ten years ahead set the next moment to 2036.
    Back in 2026 the schedule fired nothing, for ten years, and said nothing."""
    add(store)
    clock.set(datetime(2036, 11, 26, 12, 16, tzinfo=UTC))
    (ahead,) = store.fire_due(SCOPE).firings
    assert ahead.scheduled_for == datetime(2036, 11, 26, 12, 15, tzinfo=UTC)
    complete(agents)
    stranded = store.get_schedule(SCOPE, "tick")
    assert stranded is not None
    assert stranded.next_fire_at == datetime(2036, 11, 26, 12, 30, tzinfo=UTC)

    clock.set(at(12, 20))
    look = store.fire_due(SCOPE)
    assert look.firings == ()
    (notice,) = look.notices
    assert (notice.schedule_id, notice.kind) == ("tick", "realigned")
    assert "2036-11-26 12:30 UTC" in notice.message and "2026-11-26 12:30 UTC" in notice.message
    realigned = store.get_schedule(SCOPE, "tick")
    assert realigned is not None and realigned.next_fire_at == at(12, 30)
    assert realigned.status == "enabled" and realigned.revision == stranded.revision
    record = records(db)[-1]
    assert record.type == "schedule.realigned" and record.actor == SCHEDULE_ACTOR
    assert record.data == {
        "schedule": "tick",
        "agent": "reporter",
        "when": "every 15m",
        "from": "2036-11-26T12:30:00.000000+00:00",
        "to": "2026-11-26T12:30:00.000000+00:00",
    }
    # Said once: the next look finds nothing to say, and the grid is kept.
    assert store.fire_due(SCOPE) == Look()
    clock.set(at(12, 30))
    (fired,) = store.fire_due(SCOPE).firings
    assert fired.scheduled_for == at(12, 30) and fired.missed == 0
    assert SQLiteSecurityStore(db).verify(SCOPE).ok


def test_an_ordinary_correction_of_the_clock_realigns_nothing(store, db, clock):
    add(store)  # next: 12:15, a period of 15 minutes
    # 19 minutes away: a period and four minutes. Inside the margin.
    clock.set(at(11, 56))
    assert store.fire_due(SCOPE) == Look()
    # Exactly a period and the margin away is still not "too far".
    clock.set(at(11, 55))
    assert store.fire_due(SCOPE).notices == ()
    kept = store.get_schedule(SCOPE, "tick")
    assert kept is not None and kept.next_fire_at == at(12, 15)
    assert "schedule.realigned" not in [entry.type for entry in records(db)]
    # One second more is.
    clock.set(at(11, 55) - timedelta(seconds=1))
    (notice,) = store.fire_due(SCOPE).notices
    assert notice.kind == "realigned"
    moved = store.get_schedule(SCOPE, "tick")
    assert moved is not None and moved.next_fire_at == at(12, 0)


def test_a_disabled_schedule_and_a_disabled_agents_schedule_are_not_realigned(store, agents, clock):
    add(store, schedule_id="off")
    add(store, schedule_id="idle", agent_id=register(agents, "idle").id)
    assert store.disable_schedule(SCOPE, "off", actor=ACTOR)
    idle = agents.get_agent(SCOPE, "idle")
    assert idle is not None
    agents.update_agent(
        SCOPE,
        "idle",
        expected_revision=idle.revision,
        status="disabled",
        actor=ACTOR,
        confirmation="not_required",
    )
    clock.set(datetime(2016, 1, 1, tzinfo=UTC))
    # Neither fires, so neither is looked at: a look writes nothing for
    # what a person switched off.
    assert store.fire_due(SCOPE).notices == ()
    assert {s.id: s.next_fire_at for s in store.list_schedules(SCOPE)} == {
        "off": at(12, 15),
        "idle": at(12, 15),
    }


# ================================================================ failing forever
def fire_and_fail(store, agents, clock) -> str:
    clock.advance(minutes=15)
    (fired,) = store.fire_due(SCOPE).firings
    assert fail(agents) == fired.task.id
    return fired.task.id


def test_a_schedule_whose_tasks_keep_failing_is_switched_off(store, agents, db, clock):
    """M3. A schedule whose task always failed fired at a steady beat for
    ever, and every new task started with a fresh hand-back cap."""
    created = add(store)
    failed = [fire_and_fail(store, agents, clock) for _ in range(MAX_CONSECUTIVE_FAILURES - 1)]
    clock.advance(minutes=15)
    look = store.fire_due(SCOPE)
    # Four failures in a row: counted, and the fifth task is still queued.
    assert look.notices == () and len(look.firings) == 1
    counting = store.get_schedule(SCOPE, "tick")
    assert counting is not None and counting.status == "enabled"
    assert counting.consecutive_failures == MAX_CONSECUTIVE_FAILURES - 1
    assert counting.counted_task_id == failed[-1]
    last = fail(agents)

    # The look after the fifth failure switches it off, at once: not at the
    # schedule's next moment, a period later.
    look = store.fire_due(SCOPE)
    assert look.firings == ()
    (notice,) = look.notices
    assert (notice.schedule_id, notice.kind) == ("tick", "auto_disabled")
    assert "schedule enable tick" in notice.message and last in notice.message
    off = store.get_schedule(SCOPE, "tick")
    assert off is not None and off.status == "disabled" and off.revision != created.revision
    assert off.consecutive_failures == MAX_CONSECUTIVE_FAILURES == 5
    assert off.disabled_reason == (
        f"5 of its tasks failed one after the other (the last one was {last})"
    )
    record = records(db)[-1]
    assert record.type == "schedule.auto_disabled" and record.actor == SCHEDULE_ACTOR
    assert record.data == {
        "schedule": "tick",
        "agent": "reporter",
        "consecutive_failures": 5,
        "limit": 5,
        "last_task": last,
    }
    # It queues nothing more, and says nothing more.
    clock.advance(hours=3)
    assert store.fire_due(SCOPE).firings == () and store.fire_due(SCOPE).notices == ()
    assert len(agents.list_tasks(SCOPE)) == MAX_CONSECUTIVE_FAILURES

    # A person switches it on again, and the count starts from nothing.
    on = store.update_schedule(
        SCOPE,
        "tick",
        expected_revision=off.revision,
        status="enabled",
        actor=ACTOR,
        confirmation="preapproved",
    )
    assert (on.status, on.consecutive_failures, on.disabled_reason) == ("enabled", 0, "")
    clock.set(on.next_fire_at)
    look = store.fire_due(SCOPE)
    assert len(look.firings) == 1 and look.notices == ()
    fail(agents)
    again = store.fire_due(SCOPE)
    assert again.notices == ()
    counted = store.get_schedule(SCOPE, "tick")
    assert counted is not None and (counted.status, counted.consecutive_failures) == ("enabled", 1)
    assert SQLiteSecurityStore(db).verify(SCOPE).ok


def test_a_completed_task_starts_the_count_again_and_a_cancelled_one_does_not_count(
    store, agents, clock
):
    add(store)

    def count() -> int:
        store.fire_due(SCOPE)
        schedule = store.get_schedule(SCOPE, "tick")
        assert schedule is not None and schedule.status == "enabled"
        return schedule.consecutive_failures

    for _ in range(MAX_CONSECUTIVE_FAILURES - 1):
        fire_and_fail(store, agents, clock)
    assert count() == 4
    # The next task completes: the row of failures is over.
    clock.advance(minutes=15)
    (fired,) = store.fire_due(SCOPE).firings
    assert complete(agents) == fired.task.id
    assert count() == 0
    for _ in range(2):
        fire_and_fail(store, agents, clock)
    assert count() == 2
    # A person cancels the next one. That says nothing about the schedule.
    clock.advance(minutes=15)
    (queued,) = store.fire_due(SCOPE).firings
    agents.cancel_task(SCOPE, queued.task.id, actor=ACTOR)
    assert count() == 2
    # Each ending is counted once, however often a worker looks.
    assert count() == 2 and count() == 2


def test_a_task_its_worker_abandoned_counts_as_a_failure(store, agents, clock):
    add(store)
    clock.set(at(12, 15))
    (fired,) = store.fire_due(SCOPE).firings
    claim_next(agents)
    # Still running: nothing is counted, and nothing queues behind it.
    clock.advance(seconds=30)
    assert store.fire_due(SCOPE) == Look()
    running = store.get_schedule(SCOPE, "tick")
    assert running is not None and running.consecutive_failures == 0
    # The worker died. Its lease runs out, and the task had one attempt.
    clock.advance(hours=2)
    (lost,) = agents.recover_expired(SCOPE)
    assert lost.task.id == fired.task.id and lost.task.status == "failed"
    store.fire_due(SCOPE)
    counted = store.get_schedule(SCOPE, "tick")
    assert counted is not None and counted.consecutive_failures == 1
    assert counted.counted_task_id == fired.task.id


def test_changing_a_schedule_starts_the_count_again_and_disabling_it_keeps_it(store, agents, clock):
    add(store)
    for _ in range(3):
        fire_and_fail(store, agents, clock)
    store.fire_due(SCOPE)
    counted = store.get_schedule(SCOPE, "tick")
    assert counted is not None and counted.consecutive_failures == 3
    assert store.disable_schedule(SCOPE, "tick", actor=ACTOR)
    off = store.get_schedule(SCOPE, "tick")
    assert off is not None and (off.consecutive_failures, off.disabled_reason) == (3, "")
    # A person looked at it and changed what it asks for: a new start.
    on = store.update_schedule(
        SCOPE,
        "tick",
        expected_revision=off.revision,
        status="enabled",
        objective="something that works",
        actor=ACTOR,
        confirmation="preapproved",
    )
    assert on.consecutive_failures == 0


# ================================================================ the digest
def test_with_the_audit_key_the_objective_is_recorded_as_a_keyed_digest(store, db):
    """L4. An objective is a short sentence, and a plain hash of one can be
    guessed. With the key the log confirms nothing to someone without it."""
    key, other = b"k" * 32, b"o" * 32
    created = add(store, digest_key=key)
    data = records(db)[-1].data
    assert "objective_sha256" not in data
    assert data["objective_hmac_sha256"] == objective_hmac(key, OBJECTIVE)
    assert objective_hmac(key, OBJECTIVE) != objective_hmac(other, OBJECTIVE)
    assert objective_hmac(key, OBJECTIVE) != objective_hash(OBJECTIVE)
    assert objective_hmac(key, OBJECTIVE) != objective_hmac(key, OBJECTIVE + " ")
    store.update_schedule(
        SCOPE,
        "tick",
        expected_revision=created.revision,
        objective="another ZQX-objective-sentinel",
        actor=ACTOR,
        confirmation="preapproved",
        digest_key=key,
    )
    changed = records(db)[-1].data
    assert changed["objective_hmac_sha256"] == objective_hmac(key, "another ZQX-objective-sentinel")
    assert store.disable_schedule(SCOPE, "tick", actor=ACTOR, digest_key=key)
    assert records(db)[-1].data["objective_hmac_sha256"] == changed["objective_hmac_sha256"]
    assert all("ZQX" not in str(entry.model_dump()) for entry in records(db))


def test_what_would_fire_at_the_next_look_can_be_asked_without_changing_anything(
    store, agents, db, clock
):
    add(store, schedule_id="due")
    add(store, "daily 06:00", schedule_id="later")
    add(store, schedule_id="off")
    add(store, schedule_id="bad")
    add(store, schedule_id="busy", start_now=True)
    (busy,) = store.fire_due(SCOPE).firings
    assert busy.schedule_id == "busy"
    assert store.disable_schedule(SCOPE, "off", actor=ACTOR)
    raw(db, "UPDATE agent_schedules SET spec = 'every 0m' WHERE id = 'bad'")
    assert store.due_now(SCOPE, agent_id="reporter") == ()
    clock.set(at(12, 20))
    before = raw(db, "SELECT * FROM agent_schedules ORDER BY id"), len(records(db))
    # Its moment has come, it is enabled and valid, and no task of its own
    # is in the way: only "due".
    assert [s.id for s in store.due_now(SCOPE, agent_id="reporter")] == ["due"]
    assert store.due_now(SCOPE, agent_id="nobody") == ()
    assert store.due_now(OTHER, agent_id="reporter") == ()
    assert (raw(db, "SELECT * FROM agent_schedules ORDER BY id"), len(records(db))) == before
    assert store.first_firing(parse_schedule("daily 06:00")) == at(6, 0, day=27)


# ================================================================ firing
def test_a_firing_becomes_exactly_one_task_and_one_audit_record(store, agents, db, clock):
    add(store, max_attempts=2)
    clock.set(at(12, 14) + timedelta(seconds=59))
    assert store.fire_due(SCOPE).firings == ()
    clock.set(at(12, 15))
    (fired,) = store.fire_due(SCOPE).firings
    assert (fired.schedule_id, fired.agent_id, fired.missed) == ("tick", "reporter", 0)
    assert fired.scheduled_for == at(12, 15)
    task = fired.task
    assert task.status == "queued" and task.objective == OBJECTIVE and task.max_attempts == 2
    assert (task.schedule_id, task.scheduled_for, task.dedupe_key) == ("tick", at(12, 15), "")
    assert task.available_at == at(12, 15) and agents.next_due(SCOPE) == task
    # Asking again, at the same moment and later in the same period: nothing.
    assert store.fire_due(SCOPE).firings == ()
    clock.set(at(12, 29))
    assert store.fire_due(SCOPE).firings == ()
    assert len(agents.list_tasks(SCOPE)) == 1

    schedule = store.get_schedule(SCOPE, "tick")
    assert schedule is not None
    assert (schedule.next_fire_at, schedule.last_fired_at) == (at(12, 30), at(12, 15))
    assert (schedule.last_task_id, schedule.fired, schedule.passed_over) == (task.id, 1, 0)
    record = records(db)[-1]
    assert record.type == "task.enqueued" and record.actor == SCHEDULE_ACTOR
    assert record.data == {
        "task": task.id,
        "agent": "reporter",
        "max_attempts": 2,
        "schedule": "tick",
        "scheduled_for": "2026-11-26T12:15:00.000000+00:00",
        "missed": 0,
    }
    assert SQLiteSecurityStore(db).verify(SCOPE).ok


def test_a_scheduled_task_gets_the_agents_attempts_unless_the_schedule_says(store, agents, clock):
    add(store)
    clock.set(at(12, 15))
    (fired,) = store.fire_due(SCOPE).firings
    assert fired.task.max_attempts == 1


def test_firings_that_were_missed_become_one_task_not_one_each(store, agents, db, clock):
    """The machine was off for three days. A daily schedule runs once."""
    add(store, "daily 06:30")
    clock.set(at(9, 0, day=29))  # the 27th, 28th and 29th went by
    (fired,) = store.fire_due(SCOPE).firings
    assert fired.scheduled_for == at(6, 30, day=29) and fired.missed == 2
    assert len(agents.list_tasks(SCOPE)) == 1 and store.fire_due(SCOPE).firings == ()
    schedule = store.get_schedule(SCOPE, "tick")
    assert schedule is not None and schedule.next_fire_at == at(6, 30, day=30)
    assert (schedule.fired, schedule.passed_over) == (1, 2)
    # The record says what was left out.
    assert records(db)[-1].data["missed"] == 2


def test_an_interval_that_was_missed_many_times_still_queues_one_task(store, agents, clock):
    add(store, "every 1m")
    clock.advance(days=3)
    (fired,) = store.fire_due(SCOPE).firings
    assert fired.missed == 3 * 24 * 60 - 1 and len(agents.list_tasks(SCOPE)) == 1
    complete(agents)
    clock.advance(minutes=1)
    (again,) = store.fire_due(SCOPE).firings
    assert again.missed == 0 and len(agents.list_tasks(SCOPE)) == 2


def test_only_one_of_many_workers_materialises_a_firing(store, agents, db, clock):
    add(store)
    add(store, "every 5m", "other")
    clock.set(at(12, 15))
    fired: list[str] = []
    errors: list[BaseException] = []
    start = threading.Barrier(8)

    def worker() -> None:
        try:
            mine = SQLiteScheduleStore(db, busy_timeout_seconds=30, clock=clock)
            start.wait(timeout=30)
            fired.extend(firing.schedule_id for firing in mine.fire_due(SCOPE).firings)
        except BaseException as exc:  # reported by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert errors == []
    # Eight workers looked at two due schedules. Two tasks, one each.
    assert sorted(fired) == ["other", "tick"]
    tasks = agents.list_tasks(SCOPE)
    assert sorted(task.schedule_id for task in tasks) == ["other", "tick"]
    assert [entry.type for entry in records(db)].count("task.enqueued") == 2
    assert SQLiteSecurityStore(db).verify(SCOPE).ok


def test_the_database_itself_refuses_a_second_task_for_one_firing(store, agents, db, clock):
    """The second line. Even if the store's logic were wrong, two rows for
    one (schedule, moment) can't both be inserted."""
    add(store)
    clock.set(at(12, 15))
    (fired,) = store.fire_due(SCOPE).firings
    copy = (
        "INSERT INTO agent_tasks (user_id, workspace_id, id, agent_id, objective, status, "
        "queue_seq, attempts, max_attempts, runs, available_at, created_at, updated_at, "
        "schedule_id, scheduled_for) "
        "SELECT user_id, workspace_id, ?, agent_id, objective, status, queue_seq + 1, attempts, "
        "max_attempts, runs, available_at, created_at, updated_at, schedule_id, ? "
        "FROM agent_tasks WHERE id = ?"
    )
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        raw(db, copy, "tsk_forged", "2026-11-26T12:15:00.000000+00:00", fired.task.id)
    assert len(agents.list_tasks(SCOPE)) == 1
    # Another moment of the same schedule is another firing, and is fine.
    raw(db, copy, "tsk_later", "2026-11-26T12:30:00.000000+00:00", fired.task.id)
    assert len(agents.list_tasks(SCOPE)) == 2


def test_a_firing_that_cannot_be_recorded_does_not_happen(store, agents, db, clock):
    add(store)
    clock.set(at(12, 15))
    raw(db, "ALTER TABLE audit_log RENAME TO audit_log_gone")
    # Not raised any more: reported for this schedule, with the step undone.
    look = store.fire_due(SCOPE)
    assert look.firings == () and [n.kind for n in look.notices] == ["failed"]
    assert "audit_log" in look.notices[0].message
    raw(db, "ALTER TABLE audit_log_gone RENAME TO audit_log")
    # No task, and the schedule still owes the firing.
    assert agents.list_tasks(SCOPE) == ()
    schedule = store.get_schedule(SCOPE, "tick")
    assert schedule is not None and schedule.next_fire_at == at(12, 15) and schedule.fired == 0
    assert len(store.fire_due(SCOPE).firings) == 1


def test_a_schedule_never_queues_behind_its_own_unfinished_task(store, agents, clock):
    add(store)
    clock.set(at(12, 15))
    (first,) = store.fire_due(SCOPE).firings
    # The task is still queued an hour later (no worker ran, or the budget
    # was used up). Nothing piles up behind it.
    clock.set(at(13, 16))
    assert store.fire_due(SCOPE).firings == ()
    claim = claim_next(agents)
    assert store.fire_due(SCOPE).firings == ()  # running: still nothing
    assert len(agents.list_tasks(SCOPE)) == 1
    done = TaskOutcome(state="completed", execution_id="exe_1", result="done")
    agents.finish(SCOPE, claim.task.id, claim.lease_token, done)
    # Now it is over: one task for everything that went by meanwhile.
    (second,) = store.fire_due(SCOPE).firings
    assert second.scheduled_for == at(13, 15) and second.missed == 3
    assert second.task.id != first.task.id and len(agents.list_tasks(SCOPE)) == 2


def test_a_failed_or_cancelled_task_does_not_hold_its_schedule(store, agents, clock):
    add(store)
    clock.set(at(12, 15))
    (first,) = store.fire_due(SCOPE).firings
    agents.cancel_task(SCOPE, first.task.id, actor=ACTOR)
    clock.set(at(12, 30))
    assert len(store.fire_due(SCOPE).firings) == 1


def test_the_schedule_of_a_disabled_agent_queues_nothing_until_it_is_enabled(store, agents, clock):
    add(store)
    agent = agents.get_agent(SCOPE, "reporter")
    assert agent is not None
    disabled = agents.update_agent(
        SCOPE,
        "reporter",
        expected_revision=agent.revision,
        status="disabled",
        actor=ACTOR,
        confirmation="not_required",
    )
    clock.set(at(14, 1))
    assert store.fire_due(SCOPE).firings == () and agents.list_tasks(SCOPE) == ()
    agents.update_agent(
        SCOPE,
        "reporter",
        expected_revision=disabled.revision,
        status="enabled",
        actor=ACTOR,
        confirmation="preapproved",
    )
    # What went by while the agent was off is missed: one task, not eight.
    (fired,) = store.fire_due(SCOPE).firings
    assert fired.scheduled_for == at(14, 0) and fired.missed == 7


def test_only_the_named_agents_schedules_fire(store, agents, clock):
    register(agents, "other")
    add(store)
    add(store, schedule_id="tock", agent_id="other")
    clock.set(at(12, 15))
    (fired,) = store.fire_due(SCOPE, agent_id="other").firings
    assert fired.schedule_id == "tock"
    (rest,) = store.fire_due(SCOPE).firings
    assert rest.schedule_id == "tick"


def test_a_schedule_told_to_start_now_fires_at_the_next_look_and_then_on_the_grid(
    store, agents, clock
):
    created = add(store, "daily 06:30", start_now=True)
    assert created.next_fire_at == START
    (fired,) = store.fire_due(SCOPE).firings
    assert fired.scheduled_for == START and fired.missed == 0
    schedule = store.get_schedule(SCOPE, "tick")
    assert schedule is not None and schedule.next_fire_at == at(6, 30, day=27)
    complete(agents)
    assert store.fire_due(SCOPE).firings == ()
    clock.set(at(6, 30, day=27))
    (second,) = store.fire_due(SCOPE).firings
    assert second.scheduled_for == at(6, 30, day=27)


# ================================================================ changing
def test_a_schedule_is_changed_only_from_the_revision_that_was_read(store, db):
    created = add(store)
    changed = store.update_schedule(
        SCOPE,
        "tick",
        expected_revision=created.revision,
        objective="another ZQX-objective-sentinel",
        max_attempts=4,
        actor=ACTOR,
        confirmation="interactive",
    )
    assert changed.revision != created.revision and changed.max_attempts == 4
    assert changed.spec == created.spec and changed.next_fire_at == created.next_fire_at
    record = records(db)[-1]
    assert record.type == "schedule.changed" and record.data["confirmation"] == "interactive"
    assert record.data["objective_sha256"] == objective_hash("another ZQX-objective-sentinel")
    assert record.data["objective_sha256"] != objective_hash(OBJECTIVE)
    with pytest.raises(StorageError, match="changed by another command"):
        store.update_schedule(
            SCOPE,
            "tick",
            expected_revision=created.revision,
            status="disabled",
            actor=ACTOR,
            confirmation="not_required",
        )
    with pytest.raises(StorageError, match="no schedule nosuch"):
        store.update_schedule(
            SCOPE, "nosuch", expected_revision="x", actor=ACTOR, confirmation="preapproved"
        )
    for bad in ({"objective": " "}, {"max_attempts": 0}):
        with pytest.raises(StorageError):
            store.update_schedule(
                SCOPE,
                "tick",
                expected_revision=changed.revision,
                actor=ACTOR,
                confirmation="preapproved",
                **bad,
            )
    assert store.get_schedule(SCOPE, "tick") == changed


def test_a_new_timing_starts_from_the_next_moment_of_the_new_grid(store, agents, clock):
    created = add(store, "every 15m")
    clock.set(at(13, 40))  # five firings went by and were never looked at
    changed = store.update_schedule(
        SCOPE,
        "tick",
        expected_revision=created.revision,
        spec=parse_schedule("every 1h"),
        actor=ACTOR,
        confirmation="preapproved",
    )
    assert changed.spec.text == "every 1h" and changed.next_fire_at == at(14, 0)
    # What was due under the old timing is not owed under the new one.
    assert store.fire_due(SCOPE).firings == ()
    clock.set(at(14, 0))
    (fired,) = store.fire_due(SCOPE).firings
    assert fired.missed == 0


def test_a_disabled_schedule_queues_nothing_and_owes_nothing_when_enabled_again(
    store, agents, db, clock
):
    created = add(store)
    off = store.update_schedule(
        SCOPE,
        "tick",
        expected_revision=created.revision,
        status="disabled",
        actor=ACTOR,
        confirmation="not_required",
    )
    assert off.status == "disabled" and off.next_fire_at == created.next_fire_at
    clock.set(at(15, 2))
    assert store.fire_due(SCOPE).firings == () and agents.list_tasks(SCOPE) == ()
    on = store.update_schedule(
        SCOPE,
        "tick",
        expected_revision=off.revision,
        status="enabled",
        actor=ACTOR,
        confirmation="preapproved",
    )
    # A person switched it off so that it would not run: nothing is caught up.
    assert on.next_fire_at == at(15, 15) and store.fire_due(SCOPE).firings == ()
    clock.set(at(15, 15))
    (fired,) = store.fire_due(SCOPE).firings
    assert fired.missed == 0
    types = [entry.type for entry in records(db)]
    assert types.count("schedule.changed") == 2 and types.count("task.enqueued") == 1
    assert SQLiteSecurityStore(db).verify(SCOPE).ok


# ================================================================ the schema
def test_a_database_from_slice_1_is_migrated_and_keeps_its_agents_and_tasks(db, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:7])
        patch.setattr("vanthor.memory.sqlite.LATEST_VERSION", 7)
        old = SQLiteAgentStore(db)
        register(old)
        assert raw(db, "PRAGMA user_version") == [(7,)]
        # A slice 1 task row, as slice 1 wrote it: none of the new columns.
        raw(
            db,
            "INSERT INTO agent_tasks (user_id, workspace_id, id, agent_id, objective, status, "
            "queue_seq, attempts, max_attempts, runs, available_at, created_at, updated_at) "
            "VALUES ('local', 'alpha', 'tsk_old', 'reporter', 'old work', 'queued', 1, 0, 1, 0, "
            "'2026-11-26T12:00:00.000000+00:00', '2026-11-26T12:00:00.000000+00:00', "
            "'2026-11-26T12:00:00.000000+00:00')",
        )
        raw(
            db,
            "INSERT INTO agent_tasks (user_id, workspace_id, id, agent_id, objective, status, "
            "queue_seq, attempts, max_attempts, runs, available_at, created_at, updated_at) "
            "VALUES ('local', 'alpha', 'tsk_old2', 'reporter', 'old work', 'queued', 2, 0, 1, 0, "
            "'2026-11-26T12:00:00.000000+00:00', '2026-11-26T12:00:00.000000+00:00', "
            "'2026-11-26T12:00:00.000000+00:00')",
        )
        assert has_schedule_table(db) is False
    assert has_schedule_table(db) is False  # looking changes nothing
    assert raw(db, "PRAGMA user_version") == [(7,)]
    clock = Clock()
    store = SQLiteScheduleStore(db, clock=clock)
    assert raw(db, "PRAGMA user_version") == [(LATEST_VERSION,)] and LATEST_VERSION >= 8
    assert has_schedule_table(db) is True
    agents = SQLiteAgentStore(db, clock=clock)
    # Two old tasks with neither a key nor a schedule do not collide in the
    # new unique indexes, and read back with the new fields empty.
    old_tasks = agents.list_tasks(SCOPE)
    assert sorted(task.id for task in old_tasks) == ["tsk_old", "tsk_old2"]
    assert {(task.dedupe_key, task.schedule_id, task.scheduled_for) for task in old_tasks} == {
        ("", "", None)
    }
    stored = agents.get_agent(SCOPE, "reporter")
    assert stored is not None and stored.config.one_at_a_time is False
    add(store, start_now=True)
    assert len(store.fire_due(SCOPE).firings) == 1


def test_a_database_with_finished_tasks_and_runs_is_migrated_and_keeps_them(db, monkeypatch):
    """L9. Slice 1 databases that were used: tasks that completed and
    failed, their run rows, a task still queued. The new columns and the two
    unique indexes must take all of it."""
    clock = Clock()
    with monkeypatch.context() as patch:
        patch.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:7])
        patch.setattr("vanthor.memory.sqlite.LATEST_VERSION", 7)
        old = SQLiteAgentStore(db, clock=clock)
        register(old)
        assert raw(db, "PRAGMA user_version") == [(7,)]
        # Rows as slice 1 wrote them: no column of slice 2 is named.
        for number in range(3):
            raw(
                db,
                "INSERT INTO agent_tasks (user_id, workspace_id, id, agent_id, objective, "
                "status, queue_seq, attempts, max_attempts, runs, available_at, created_at, "
                "updated_at) VALUES ('local', 'alpha', ?, 'reporter', ?, 'queued', ?, 0, 1, "
                "0, ?, ?, ?)",
                f"tsk_old{number}",
                f"old work {number}",
                number + 1,
                *(["2026-11-26T12:00:00.000000+00:00"] * 3),
            )
        # Two of them ended, each with its run row.
        for task_id, state in (("tsk_old0", "completed"), ("tsk_old1", "failed")):
            raw(
                db,
                "UPDATE agent_tasks SET status = ?, attempts = 1, runs = 1, started_at = ?, "
                "finished_at = ?, execution_id = 'exe_old', result = ?, error_code = ? "
                "WHERE id = ?",
                state,
                "2026-11-26T12:01:00.000000+00:00",
                "2026-11-26T12:02:00.000000+00:00",
                "425" if state == "completed" else None,
                "" if state == "completed" else "max_iterations",
                task_id,
            )
            raw(
                db,
                "INSERT INTO agent_runs (user_id, workspace_id, task_id, run, agent_id, worker, "
                "started_at, finished_at, outcome, counted, execution_id, error_code, "
                "iterations, tool_calls, model_calls, input_tokens, output_tokens) "
                "VALUES ('local', 'alpha', ?, 1, 'reporter', 'wrk_old', ?, ?, ?, 1, 'exe_old', "
                "?, 2, 1, 2, 30, 12)",
                task_id,
                "2026-11-26T12:01:00.000000+00:00",
                "2026-11-26T12:02:00.000000+00:00",
                state,
                "" if state == "completed" else "max_iterations",
            )
        assert raw(db, "PRAGMA user_version") == [(7,)]
    store = SQLiteScheduleStore(db, clock=clock)
    assert raw(db, "PRAGMA user_version") == [(LATEST_VERSION,)]
    agents = SQLiteAgentStore(db, clock=clock)
    tasks = {task.id: task for task in agents.list_tasks(SCOPE)}
    assert {task_id: task.status for task_id, task in tasks.items()} == {
        "tsk_old0": "completed",
        "tsk_old1": "failed",
        "tsk_old2": "queued",
    }
    assert tasks["tsk_old0"].result == "425" and tasks["tsk_old1"].error_code == "max_iterations"
    assert {(t.dedupe_key, t.schedule_id, t.scheduled_for) for t in tasks.values()} == {
        ("", "", None)
    }
    runs = agents.list_runs(SCOPE)
    assert sorted((run.task_id, run.outcome, run.model_calls) for run in runs) == [
        ("tsk_old0", "completed", 2),
        ("tsk_old1", "failed", 2),
    ]
    (metrics,) = agents.metrics(SCOPE)
    assert metrics.agent_id == "reporter"
    # And the migrated file works: the queued task runs, a schedule fires
    # behind the old rows, and a key is taken once.
    assert complete(agents) == "tsk_old2"
    add(store, start_now=True)
    (fired,) = store.fire_due(SCOPE).firings
    assert fired.task.schedule_id == "tick"
    once = agents.enqueue_once(SCOPE, "reporter", "x", dedupe_key="k", actor=ACTOR)
    assert (
        once.created
        and not agents.enqueue_once(SCOPE, "reporter", "x", dedupe_key="k", actor=ACTOR).created
    )


def test_looking_for_the_table_creates_nothing(db):
    assert has_schedule_table(db) is False
    assert not db.exists() and not db.parent.exists()


# ================================================================ backoff
def test_the_wait_doubles_with_every_failure_and_ends_at_a_week():
    assert [backoff_seconds(300, times) for times in (0, 1, 2, 3, 4)] == [300, 300, 600, 1200, 2400]
    assert backoff_seconds(0, 9) == 0
    week = 7 * 24 * 3600.0
    assert backoff_seconds(300, 40) == week and backoff_seconds(300, 10_000) == week
    assert backoff_seconds(week, 2) == week
