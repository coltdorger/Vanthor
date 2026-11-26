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
    Due,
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


def records(db: Path, scope: Scope = SCOPE):
    return list(SQLiteSecurityStore(db).list_records(scope, limit=200))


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
    assert store.fire_due(OTHER) == ()
    assert agents.list_tasks(SCOPE) == ()
    # And the other workspace's agent of the same name gets none of it.
    register(agents, scope=OTHER)
    (fired,) = store.fire_due(SCOPE)
    assert agents.list_tasks(OTHER) == () and fired.task.scope == SCOPE


def test_a_stored_schedule_that_does_not_parse_is_an_error_not_a_guess(store, db, clock):
    add(store)
    clock.set(at(12, 15))
    raw(db, "UPDATE agent_schedules SET spec = 'every 15 parsecs'")
    with pytest.raises(StorageError, match="not valid"):
        store.get_schedule(SCOPE, "tick")
    with pytest.raises(StorageError, match="not valid"):
        store.fire_due(SCOPE)
    raw(db, "UPDATE agent_schedules SET spec = 'every 15m', missed = 'always'")
    with pytest.raises(StorageError, match="not valid"):
        store.list_schedules(SCOPE)


# ================================================================ firing
def test_a_firing_becomes_exactly_one_task_and_one_audit_record(store, agents, db, clock):
    add(store, max_attempts=2)
    clock.set(at(12, 14) + timedelta(seconds=59))
    assert store.fire_due(SCOPE) == ()
    clock.set(at(12, 15))
    (fired,) = store.fire_due(SCOPE)
    assert (fired.schedule_id, fired.agent_id, fired.missed) == ("tick", "reporter", 0)
    assert fired.scheduled_for == at(12, 15)
    task = fired.task
    assert task.status == "queued" and task.objective == OBJECTIVE and task.max_attempts == 2
    assert (task.schedule_id, task.scheduled_for, task.dedupe_key) == ("tick", at(12, 15), "")
    assert task.available_at == at(12, 15) and agents.next_due(SCOPE) == task
    # Asking again, at the same moment and later in the same period: nothing.
    assert store.fire_due(SCOPE) == ()
    clock.set(at(12, 29))
    assert store.fire_due(SCOPE) == ()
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
    (fired,) = store.fire_due(SCOPE)
    assert fired.task.max_attempts == 1


def test_firings_that_were_missed_become_one_task_not_one_each(store, agents, db, clock):
    """The machine was off for three days. A daily schedule runs once."""
    add(store, "daily 06:30")
    clock.set(at(9, 0, day=29))  # the 27th, 28th and 29th went by
    (fired,) = store.fire_due(SCOPE)
    assert fired.scheduled_for == at(6, 30, day=29) and fired.missed == 2
    assert len(agents.list_tasks(SCOPE)) == 1 and store.fire_due(SCOPE) == ()
    schedule = store.get_schedule(SCOPE, "tick")
    assert schedule is not None and schedule.next_fire_at == at(6, 30, day=30)
    assert (schedule.fired, schedule.passed_over) == (1, 2)
    # The record says what was left out.
    assert records(db)[-1].data["missed"] == 2


def test_an_interval_that_was_missed_many_times_still_queues_one_task(store, agents, clock):
    add(store, "every 1m")
    clock.advance(days=3)
    (fired,) = store.fire_due(SCOPE)
    assert fired.missed == 3 * 24 * 60 - 1 and len(agents.list_tasks(SCOPE)) == 1
    complete(agents)
    clock.advance(minutes=1)
    (again,) = store.fire_due(SCOPE)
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
            fired.extend(firing.schedule_id for firing in mine.fire_due(SCOPE))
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
    (fired,) = store.fire_due(SCOPE)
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
    with pytest.raises(StorageError):
        store.fire_due(SCOPE)
    raw(db, "ALTER TABLE audit_log_gone RENAME TO audit_log")
    # No task, and the schedule still owes the firing.
    assert agents.list_tasks(SCOPE) == ()
    schedule = store.get_schedule(SCOPE, "tick")
    assert schedule is not None and schedule.next_fire_at == at(12, 15) and schedule.fired == 0
    assert len(store.fire_due(SCOPE)) == 1


def test_a_schedule_never_queues_behind_its_own_unfinished_task(store, agents, clock):
    add(store)
    clock.set(at(12, 15))
    (first,) = store.fire_due(SCOPE)
    # The task is still queued an hour later (no worker ran, or the budget
    # was used up). Nothing piles up behind it.
    clock.set(at(13, 16))
    assert store.fire_due(SCOPE) == ()
    claim = claim_next(agents)
    assert store.fire_due(SCOPE) == ()  # running: still nothing
    assert len(agents.list_tasks(SCOPE)) == 1
    done = TaskOutcome(state="completed", execution_id="exe_1", result="done")
    agents.finish(SCOPE, claim.task.id, claim.lease_token, done)
    # Now it is over: one task for everything that went by meanwhile.
    (second,) = store.fire_due(SCOPE)
    assert second.scheduled_for == at(13, 15) and second.missed == 3
    assert second.task.id != first.task.id and len(agents.list_tasks(SCOPE)) == 2


def test_a_failed_or_cancelled_task_does_not_hold_its_schedule(store, agents, clock):
    add(store)
    clock.set(at(12, 15))
    (first,) = store.fire_due(SCOPE)
    agents.cancel_task(SCOPE, first.task.id, actor=ACTOR)
    clock.set(at(12, 30))
    assert len(store.fire_due(SCOPE)) == 1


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
    assert store.fire_due(SCOPE) == () and agents.list_tasks(SCOPE) == ()
    agents.update_agent(
        SCOPE,
        "reporter",
        expected_revision=disabled.revision,
        status="enabled",
        actor=ACTOR,
        confirmation="preapproved",
    )
    # What went by while the agent was off is missed: one task, not eight.
    (fired,) = store.fire_due(SCOPE)
    assert fired.scheduled_for == at(14, 0) and fired.missed == 7


def test_only_the_named_agents_schedules_fire(store, agents, clock):
    register(agents, "other")
    add(store)
    add(store, schedule_id="tock", agent_id="other")
    clock.set(at(12, 15))
    (fired,) = store.fire_due(SCOPE, agent_id="other")
    assert fired.schedule_id == "tock"
    (rest,) = store.fire_due(SCOPE)
    assert rest.schedule_id == "tick"


def test_a_schedule_told_to_start_now_fires_at_the_next_look_and_then_on_the_grid(
    store, agents, clock
):
    created = add(store, "daily 06:30", start_now=True)
    assert created.next_fire_at == START
    (fired,) = store.fire_due(SCOPE)
    assert fired.scheduled_for == START and fired.missed == 0
    schedule = store.get_schedule(SCOPE, "tick")
    assert schedule is not None and schedule.next_fire_at == at(6, 30, day=27)
    complete(agents)
    assert store.fire_due(SCOPE) == ()
    clock.set(at(6, 30, day=27))
    (second,) = store.fire_due(SCOPE)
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
    assert store.fire_due(SCOPE) == ()
    clock.set(at(14, 0))
    (fired,) = store.fire_due(SCOPE)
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
    assert store.fire_due(SCOPE) == () and agents.list_tasks(SCOPE) == ()
    on = store.update_schedule(
        SCOPE,
        "tick",
        expected_revision=off.revision,
        status="enabled",
        actor=ACTOR,
        confirmation="preapproved",
    )
    # A person switched it off so that it would not run: nothing is caught up.
    assert on.next_fire_at == at(15, 15) and store.fire_due(SCOPE) == ()
    clock.set(at(15, 15))
    (fired,) = store.fire_due(SCOPE)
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
    assert len(store.fire_due(SCOPE)) == 1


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
