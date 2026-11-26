"""Retention: what a prune removes, and what it can never remove
(ADR-0020, section 12.1).

Time is handed to every store here. Nothing sleeps, and "old" is a moment
the test chooses.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from vanthor.core.errors import StorageError
from vanthor.memory import Scope, SQLiteSecurityStore, sqlite_retention
from vanthor.memory.agents import AgentConfig, Claim, TaskOutcome
from vanthor.memory.audit import RETENTION_PRUNED
from vanthor.memory.retention import (
    CURSOR_END,
    MAX_PRUNE_BATCH,
    PruneRequest,
    PruneResult,
    Retention,
)
from vanthor.memory.runlog import EventRow
from vanthor.memory.schedules import parse_schedule
from vanthor.memory.sqlite import LATEST_VERSION, MIGRATIONS
from vanthor.memory.sqlite_agents import SQLiteAgentStore
from vanthor.memory.sqlite_retention import (
    OLDEST_PRUNABLE_VERSION,
    SQLiteRetention,
    has_prunable_tables,
)
from vanthor.memory.sqlite_runlog import SQLiteRunLog
from vanthor.memory.sqlite_schedules import SQLiteScheduleStore
from vanthor.memory.sqlite_triggers import SQLiteTriggerStore
from vanthor.memory.sqlite_usage import SQLiteUsageStore

SCOPE = Scope(user_id="local", workspace_id="alpha")
OTHER = Scope(user_id="local", workspace_id="beta")
START = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)
ACTOR = "os:test"
# Text that can't be part of an ID, a digest or a number.
OBJECTIVE = "ZQX-objective-sentinel"
ANSWER = "ZQX-answer-sentinel"
EVENT_TEXT = "ZQX-event-sentinel"


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "data" / "vanthor.db"


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def agents(db: Path, clock: Clock) -> SQLiteAgentStore:
    store = SQLiteAgentStore(db, clock=clock)
    for scope in (SCOPE, OTHER):
        for name in ("a", "b"):
            store.create_agent(
                scope,
                name,
                AgentConfig(tools=("calculator",)),
                actor=ACTOR,
                confirmation="preapproved",
            )
    return store


@pytest.fixture
def retention(db: Path, clock: Clock, agents: SQLiteAgentStore) -> SQLiteRetention:
    return SQLiteRetention(db, clock=clock)


def raw(db: Path, sql: str, *values: object) -> list[tuple]:
    connection = sqlite3.connect(db)
    try:
        rows = connection.execute(sql, values).fetchall()
        connection.commit()
        return rows
    finally:
        connection.close()


def count(db: Path, table: str, scope: Scope = SCOPE) -> int:
    return raw(
        db,
        f"SELECT COUNT(*) FROM {table} WHERE user_id = ? AND workspace_id = ?",  # noqa: S608 - a test's table name
        scope.user_id,
        scope.workspace_id,
    )[0][0]


def claim(agents: SQLiteAgentStore, task_id: str, scope: Scope = SCOPE) -> Claim:
    task = agents.get_task(scope, task_id)
    assert task is not None
    agent = agents.get_agent(scope, task.agent_id)
    assert agent is not None
    held = agents.claim(scope, task_id, worker="wrk_a", agent_revision=agent.revision)
    assert held is not None
    return held


def finished(
    agents: SQLiteAgentStore,
    db: Path,
    *,
    agent: str = "a",
    state: str = "completed",
    events: int = 2,
    scope: Scope = SCOPE,
    key: str | None = None,
) -> str:
    """A task that ran and ended now, with a run and ``events`` stored events."""
    task = (
        agents.enqueue(scope, agent, OBJECTIVE, actor=ACTOR)
        if key is None
        else agents.enqueue_once(scope, agent, OBJECTIVE, dedupe_key=key, actor=ACTOR).task
    )
    held = claim(agents, task.id, scope)
    SQLiteRunLog(db).append(
        scope,
        task.id,
        held.run,
        held.lease_token,
        [
            EventRow(seq=seq, at=START, type="tool.completed", data=f'{{"text": "{EVENT_TEXT}"}}')
            for seq in range(events)
        ],
    )
    outcome = (
        TaskOutcome(state="completed", execution_id="exe_1", result=ANSWER)
        if state == "completed"
        else TaskOutcome(state="failed", execution_id="exe_1", error_code="provider_error")
    )
    assert agents.finish(scope, task.id, held.lease_token, outcome).accepted
    return task.id


def before(clock: Clock, **age: float) -> datetime:
    return clock.now - timedelta(**age)


def prune(
    retention: SQLiteRetention, request: PruneRequest, scope: Scope = SCOPE, **options: object
) -> PruneResult:
    """One batch, when the test says which (``limit``, a cursor). Otherwise
    a whole prune as the command makes it: what a look showed is handed to
    the first batch, and each batch goes on where the one before ended."""
    if options:
        return retention.prune(scope, request, actor=ACTOR, confirmation="preapproved", **options)
    shown = retention.preview(scope, request)
    total = PruneResult()
    for number in range(50):
        batch = retention.prune(
            scope,
            request,
            actor=ACTOR,
            confirmation="preapproved",
            cursor=total.cursor,
            events_cursor=total.events_cursor,
            shown=None if number else shown,
            most_tasks=max(shown.tasks - total.tasks, 0),
        )
        total = total.plus(batch)
        if not batch.more:
            return total
    raise AssertionError("a prune that does not end")


def audit(db: Path, scope: Scope = SCOPE):
    return SQLiteSecurityStore(db).list_records(scope, limit=1000)


# ================================================================ what goes
def test_the_store_is_the_protocol(retention):
    assert isinstance(retention, Retention)


def test_a_finished_task_older_than_the_moment_goes_with_its_runs_and_events(
    agents, retention, db, clock
):
    old = finished(agents, db)
    clock.advance(days=100)
    new = finished(agents, db)
    request = PruneRequest(tasks_before=before(clock, days=90))
    look = retention.preview(SCOPE, request)
    assert (look.tasks, look.runs, look.events) == (1, 1, 2)
    assert look.by_status == (("completed", 1),)
    # A look changes nothing.
    assert agents.get_task(SCOPE, old) is not None and count(db, "agent_run_events") == 4
    removed = prune(retention, request)
    assert (removed.tasks, removed.runs, removed.events, removed.more) == (1, 1, 2, False)
    assert agents.get_task(SCOPE, old) is None
    assert agents.get_task(SCOPE, new) is not None
    assert (count(db, "agent_tasks"), count(db, "agent_runs"), count(db, "agent_run_events")) == (
        1,
        1,
        2,
    )
    # Nothing of the removed task is left in the file's tables it was in.
    assert agents.list_runs(SCOPE, task_id=old) == ()
    assert SQLiteRunLog(db).list_events(SCOPE, old) == ()


@pytest.mark.parametrize("state", ["completed", "failed", "cancelled"])
def test_every_way_a_task_can_be_over_can_be_pruned(agents, retention, db, clock, state):
    if state == "cancelled":
        task = agents.enqueue(SCOPE, "a", OBJECTIVE, actor=ACTOR)
        agents.cancel_task(SCOPE, task.id, actor=ACTOR)
        task_id = task.id
    else:
        task_id = finished(agents, db, state=state)
    clock.advance(days=2)
    removed = prune(retention, PruneRequest(tasks_before=before(clock, days=1)))
    assert removed.by_status == ((state, 1),) and agents.get_task(SCOPE, task_id) is None


def test_only_the_events_go_when_only_events_are_asked_for(agents, retention, db, clock):
    task_id = finished(agents, db, events=3)
    clock.advance(days=10)
    request = PruneRequest(events_before=before(clock, days=7))
    assert retention.preview(SCOPE, request).events == 3
    removed = prune(retention, request)
    assert (removed.tasks, removed.runs, removed.events) == (0, 0, 3)
    # The task, its answer and its run are all there: the metrics keep
    # every number.
    kept = agents.get_task(SCOPE, task_id)
    assert kept is not None and kept.result == ANSWER
    assert len(agents.list_runs(SCOPE, task_id=task_id)) == 1
    (metrics,) = agents.metrics(SCOPE, agent_id="a")
    assert metrics.completed == 1
    assert SQLiteRunLog(db).list_events(SCOPE, task_id) == ()
    # Asking again removes nothing and records nothing.
    records = len(audit(db))
    assert prune(retention, request).empty and len(audit(db)) == records


def test_both_ages_at_once_each_do_their_part(agents, retention, db, clock):
    oldest = finished(agents, db, events=2)
    clock.advance(days=60)
    middle = finished(agents, db, events=5)
    clock.advance(days=40)
    newest = finished(agents, db, events=1)
    request = PruneRequest(tasks_before=before(clock, days=90), events_before=before(clock, days=7))
    look = retention.preview(SCOPE, request)
    assert (look.tasks, look.runs, look.events) == (1, 1, 7)
    removed = prune(retention, request)
    assert (removed.tasks, removed.runs, removed.events) == (1, 1, 7)
    assert agents.get_task(SCOPE, oldest) is None
    assert agents.get_task(SCOPE, middle) is not None
    assert SQLiteRunLog(db).list_events(SCOPE, middle) == ()
    assert len(SQLiteRunLog(db).list_events(SCOPE, newest)) == 1


def test_one_agent_alone_can_be_pruned(agents, retention, db, clock):
    mine, theirs = finished(agents, db, agent="a"), finished(agents, db, agent="b")
    clock.advance(days=2)
    removed = prune(retention, PruneRequest(tasks_before=before(clock, days=1), agent_id="a"))
    assert removed.tasks == 1
    assert agents.get_task(SCOPE, mine) is None and agents.get_task(SCOPE, theirs) is not None


def test_a_task_that_ended_at_the_moment_itself_stays(agents, retention, db, clock):
    task_id = finished(agents, db)
    # "Before" is strict: the moment a task ended is not before itself.
    assert prune(retention, PruneRequest(tasks_before=clock.now)).empty
    assert agents.get_task(SCOPE, task_id) is not None
    assert prune(retention, PruneRequest(tasks_before=clock.now + timedelta(microseconds=1))).tasks


# ================================================================ what can never go
def test_a_queued_and_a_running_task_are_never_removed_however_old(agents, retention, db, clock):
    queued = agents.enqueue(SCOPE, "a", OBJECTIVE, actor=ACTOR)
    running = agents.enqueue(SCOPE, "b", OBJECTIVE, actor=ACTOR)
    held = claim(agents, running.id)
    SQLiteRunLog(db).append(
        SCOPE,
        running.id,
        held.run,
        held.lease_token,
        [EventRow(seq=0, at=START, type="execution.started", data="{}")],
    )
    clock.advance(days=4000)
    far = clock.now + timedelta(days=4000)
    request = PruneRequest(tasks_before=far, events_before=far)
    assert retention.preview(SCOPE, request).empty
    assert prune(retention, request).empty
    assert agents.get_task(SCOPE, queued.id) is not None
    assert agents.get_task(SCOPE, running.id) is not None
    assert count(db, "agent_run_events") == 1 and count(db, "agent_runs") == 1
    # And the running one can still be finished by the worker that holds it.
    done = TaskOutcome(state="completed", execution_id="exe_1", result=ANSWER)
    assert agents.finish(SCOPE, running.id, held.lease_token, done).accepted


def test_a_task_that_was_retried_is_not_removed_while_it_waits(agents, retention, db, clock):
    task_id = finished(agents, db, state="failed")
    clock.advance(days=100)
    agents.retry_task(SCOPE, task_id, actor=ACTOR)
    far = clock.now + timedelta(days=1)
    assert prune(retention, PruneRequest(tasks_before=far, events_before=far)).empty
    # Its earlier run and that run's events are part of a task that is not
    # over, so they stay too.
    assert count(db, "agent_runs") == 1 and count(db, "agent_run_events") == 2


def test_the_audit_log_is_never_touched_and_stays_whole(agents, retention, db, clock):
    for _ in range(3):
        finished(agents, db)
    log = SQLiteSecurityStore(db)
    records = audit(db)
    clock.advance(days=2)
    removed = prune(retention, PruneRequest(tasks_before=before(clock, days=1)))
    assert removed.tasks == 3
    after = audit(db)
    # Every record that was there is there, unchanged, and one was added.
    assert after[: len(records)] == records and len(after) == len(records) + 1
    status = log.verify(SCOPE)
    assert status.ok and status.records == len(after)
    # The tasks are gone and the log still says they were queued, claimed
    # and finished.
    assert [r.type for r in records].count("task.finished") == 3


def test_the_record_holds_counts_and_moments_and_no_content(agents, retention, db, clock):
    finished(agents, db, key="report:1")
    finished(agents, db, state="failed", events=4)
    clock.advance(days=2)
    cut = before(clock, days=1)
    prune(retention, PruneRequest(tasks_before=cut, agent_id="a"))
    record = audit(db)[-1]
    assert record.type == RETENTION_PRUNED and record.actor == ACTOR
    assert record.data == {
        "tasks": 2,
        "by_status": {"completed": 1, "failed": 1},
        "runs": 2,
        "events": 6,
        "keys_kept": 1,
        "skipped": 0,
        "tasks_before": cut.isoformat(timespec="microseconds"),
        "events_before": None,
        "agent": "a",
        "confirmation": "preapproved",
    }
    # The whole log, with no field left out.
    text = repr(raw(db, "SELECT * FROM audit_log"))
    for sentinel in (OBJECTIVE, ANSWER, EVENT_TEXT):
        assert sentinel not in text


def test_no_record_no_removal(agents, retention, db, clock, monkeypatch):
    task_id = finished(agents, db)
    clock.advance(days=2)

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise StorageError("the audit log could not be written")

    monkeypatch.setattr("vanthor.memory.sqlite_retention.append_record", refuse)
    with pytest.raises(StorageError, match="could not be written"):
        prune(retention, PruneRequest(tasks_before=before(clock, days=1)))
    # The removal and its record are one transaction: neither happened.
    assert agents.get_task(SCOPE, task_id) is not None
    assert (count(db, "agent_runs"), count(db, "agent_run_events")) == (1, 2)


def test_the_usage_ledger_is_never_touched(agents, retention, db, clock):
    from decimal import Decimal

    from vanthor.memory.usage import RunUsage

    ledger = SQLiteUsageStore(db, clock=clock)
    ledger.reserve(
        SCOPE, execution_id="exe_1", currency="USD", max_cost=Decimal("1"), timeout_seconds=60
    )
    ledger.settle(
        SCOPE,
        "exe_1",
        RunUsage(
            state="completed", currency="USD", cost=Decimal("0.25"), known_cost=Decimal("0.25")
        ),
    )
    finished(agents, db)
    clock.advance(days=2)
    rows = raw(db, "SELECT * FROM usage_runs")
    assert prune(retention, PruneRequest(tasks_before=before(clock, days=1))).tasks == 1
    assert raw(db, "SELECT * FROM usage_runs") == rows and len(rows) == 1


def test_another_workspace_is_not_touched(agents, retention, db, clock):
    mine = finished(agents, db)
    theirs = finished(agents, db, scope=OTHER)
    clock.advance(days=2)
    request = PruneRequest(tasks_before=before(clock, days=1))
    assert prune(retention, request).tasks == 1
    assert agents.get_task(SCOPE, mine) is None
    assert agents.get_task(OTHER, theirs) is not None
    assert (count(db, "agent_runs", OTHER), count(db, "agent_run_events", OTHER)) == (1, 2)
    assert [r.type for r in audit(db, OTHER)].count(RETENTION_PRUNED) == 0


# ================================================================ what is kept back
def triggered_chain(agents: SQLiteAgentStore, db: Path, clock: Clock) -> tuple[str, str]:
    """A task of ``a`` that completed and set off a follow-up for ``b``,
    which is still queued. Returns the two task IDs."""
    SQLiteTriggerStore(db, clock=clock).create_trigger(
        SCOPE,
        "then",
        source_agent_id="a",
        on="completed",
        target_agent_id="b",
        objective=OBJECTIVE,
        actor=ACTOR,
        confirmation="preapproved",
    )
    root = finished(agents, db)
    (follow_up,) = agents.list_tasks(SCOPE, agent_id="b")
    assert follow_up.chain_root == root and follow_up.status == "queued"
    return root, follow_up.id


def test_a_chain_that_is_still_going_keeps_its_old_tasks(agents, retention, db, clock):
    root, follow_up = triggered_chain(agents, db, clock)
    clock.advance(days=100)
    request = PruneRequest(tasks_before=before(clock, days=1))
    look = retention.preview(SCOPE, request)
    # The root is old enough and over, and stays: its chain is counted by
    # its tasks, and one of them is still queued.
    assert (look.tasks, look.kept_chain, look.kept_latest) == (0, 1, 0)
    assert prune(retention, request).empty
    assert agents.get_task(SCOPE, root) is not None
    # When the chain is over, so is the reason. (The follow-up is the task
    # the trigger queued last, and that one is kept on.)
    held = claim(agents, follow_up)
    agents.finish(
        SCOPE,
        follow_up,
        held.lease_token,
        TaskOutcome(state="completed", execution_id="exe_2", result=ANSWER),
    )
    clock.advance(days=100)
    request = PruneRequest(tasks_before=before(clock, days=1))
    removed = prune(retention, request)
    assert (removed.tasks, removed.kept_chain, removed.kept_latest) == (1, 0, 1)
    assert agents.get_task(SCOPE, root) is None and agents.get_task(SCOPE, follow_up) is not None


def test_the_newest_task_of_a_schedule_is_kept(agents, retention, db, clock):
    schedules = SQLiteScheduleStore(db, clock=clock)
    schedules.create_schedule(
        SCOPE,
        "hourly",
        agent_id="a",
        spec=parse_schedule("every 1h"),
        objective=OBJECTIVE,
        start_now=True,
        actor=ACTOR,
        confirmation="preapproved",
    )
    tasks: list[str] = []
    for _ in range(3):
        (firing,) = schedules.fire_due(SCOPE).firings
        held = claim(agents, firing.task.id)
        agents.finish(
            SCOPE,
            firing.task.id,
            held.lease_token,
            TaskOutcome(state="completed", execution_id="exe_1", result=ANSWER),
        )
        tasks.append(firing.task.id)
        clock.advance(hours=1)
    clock.advance(days=100)
    removed = prune(retention, PruneRequest(tasks_before=before(clock, days=1)))
    # Kept: the task the schedule queued last, and the one it counted last
    # (how its task ended is counted when the schedule next looks, so until
    # then that is the task before).
    assert (removed.tasks, removed.kept_latest) == (1, 2)
    assert agents.get_task(SCOPE, tasks[0]) is None
    assert agents.get_task(SCOPE, tasks[1]) is not None
    assert agents.get_task(SCOPE, tasks[2]) is not None
    # The schedule goes on as it did: its last task is there and is over.
    (firing,) = schedules.fire_due(SCOPE).firings
    assert firing.schedule_id == "hourly"


# ================================================================ keys
def test_a_pruned_tasks_key_is_never_free_again(agents, retention, db, clock):
    task_id = finished(agents, db, key="report:2026-11-26")
    clock.advance(days=2)
    request = PruneRequest(tasks_before=before(clock, days=1))
    assert retention.preview(SCOPE, request).keys == 1
    assert prune(retention, request).keys == 1
    assert agents.get_task(SCOPE, task_id) is None
    records = len(audit(db))
    with pytest.raises(StorageError) as refused:
        agents.enqueue_once(SCOPE, "a", OBJECTIVE, dedupe_key="report:2026-11-26", actor=ACTOR)
    message = refused.value.message
    assert task_id in message and "agents prune" in message and "never free again" in message
    # Nothing was queued and nothing was recorded.
    assert agents.list_tasks(SCOPE) == () and len(audit(db)) == records
    # The key is the agent's: another agent, another workspace and another
    # key are as free as they were.
    assert agents.enqueue_once(
        SCOPE, "b", OBJECTIVE, dedupe_key="report:2026-11-26", actor=ACTOR
    ).created
    assert agents.enqueue_once(
        OTHER, "a", OBJECTIVE, dedupe_key="report:2026-11-26", actor=ACTOR
    ).created
    assert agents.enqueue_once(
        SCOPE, "a", OBJECTIVE, dedupe_key="report:other", actor=ACTOR
    ).created


# ================================================================ batches and bad rows
def test_a_large_prune_is_several_writes_each_with_its_record(agents, retention, db, clock):
    for _ in range(5):
        finished(agents, db, events=1)
    clock.advance(days=2)
    request = PruneRequest(tasks_before=before(clock, days=1))
    first = prune(retention, request, limit=2)
    assert (first.tasks, first.more) == (2, True)
    second = prune(retention, request, limit=2, cursor=first.cursor)
    third = prune(retention, request, limit=2, cursor=second.cursor)
    assert (second.tasks, second.more, third.tasks, third.more) == (2, True, 1, False)
    total = first.plus(second).plus(third)
    assert (total.tasks, total.runs, total.events) == (5, 5, 5)
    assert count(db, "agent_tasks") == 0
    assert [r.type for r in audit(db)].count(RETENTION_PRUNED) == 3
    assert SQLiteSecurityStore(db).verify(SCOPE).ok
    for bad in (0, MAX_PRUNE_BATCH + 1):
        with pytest.raises(StorageError, match="1 to 500 tasks"):
            prune(retention, request, limit=bad)


def test_events_that_go_for_their_age_alone_go_a_batch_at_a_time(agents, retention, db, clock):
    """Review M1: this was one DELETE over every old event, under one lock."""
    tasks = [finished(agents, db, events=2) for _ in range(5)]
    bare = finished(agents, db, events=0)
    clock.advance(days=2)
    request = PruneRequest(events_before=before(clock, days=1))
    first = prune(retention, request, limit=2)
    assert (first.events, first.tasks, first.more) == (4, 0, True)
    second = prune(retention, request, limit=2, events_cursor=first.events_cursor)
    assert (second.events, second.more) == (4, True)
    third = prune(retention, request, limit=2, events_cursor=second.events_cursor)
    # The last batch knows it is the last: the part is over, and a batch
    # after it would not even look.
    assert (third.events, third.more, third.events_cursor) == (2, False, CURSOR_END)
    after = prune(retention, request, limit=2, events_cursor=third.events_cursor)
    assert after.empty and not after.more
    assert count(db, "agent_run_events") == 0
    assert all(agents.get_task(SCOPE, task_id) is not None for task_id in [*tasks, bare])
    assert [r.type for r in audit(db)].count(RETENTION_PRUNED) == 3
    assert SQLiteSecurityStore(db).verify(SCOPE).ok


def test_events_first_and_then_the_tasks_each_in_batches_of_their_own(agents, retention, db, clock):
    old = [finished(agents, db, events=1) for _ in range(3)]
    clock.advance(days=60)
    recent = [finished(agents, db, events=1) for _ in range(3)]
    clock.advance(days=40)
    request = PruneRequest(tasks_before=before(clock, days=90), events_before=before(clock, days=7))
    seen, cursor, events_cursor = [], 0, 0
    for _ in range(20):
        batch = prune(retention, request, limit=2, cursor=cursor, events_cursor=events_cursor)
        seen.append((batch.tasks, batch.events))
        cursor, events_cursor = batch.cursor, batch.events_cursor
        if not batch.more:
            break
    # Six tasks' events, two tasks a batch, and no task among them. Then the
    # three old tasks, whose events are gone by then.
    assert seen == [(0, 2), (0, 2), (0, 2), (2, 0), (1, 0)]
    assert all(agents.get_task(SCOPE, task_id) is None for task_id in old)
    assert all(agents.get_task(SCOPE, task_id) is not None for task_id in recent)
    assert count(db, "agent_run_events") == 0


def test_only_the_first_batch_counts_and_no_other(agents, retention, db, clock, monkeypatch):
    """Review M1: every batch made the five counts of a look, which read
    every old task. A batch reads the rows it removes."""
    for _ in range(5):
        finished(agents, db, events=1)
    clock.advance(days=2)
    request = PruneRequest(tasks_before=before(clock, days=1))
    shown = retention.preview(SCOPE, request)
    counted = []
    count_all = sqlite_retention._count

    def counting(*args: object) -> PruneResult:
        counted.append(1)
        return count_all(*args)

    monkeypatch.setattr(sqlite_retention, "_count", counting)
    first = prune(retention, request, limit=2, shown=shown, most_tasks=5)
    assert counted == [1]
    second = prune(retention, request, limit=2, cursor=first.cursor, most_tasks=3)
    third = prune(retention, request, limit=2, cursor=second.cursor, most_tasks=1)
    assert counted == [1]
    assert (first.tasks, second.tasks, third.tasks, third.more) == (2, 2, 1, False)


def test_between_two_batches_the_write_lock_is_free(agents, retention, db, clock):
    """Review M1. Not a matter of timing: after a batch returns, a writer
    that does not wait at all gets the lock."""
    for _ in range(4):
        finished(agents, db, events=1)
    clock.advance(days=2)
    request = PruneRequest(tasks_before=before(clock, days=1))
    first = prune(retention, request, limit=2)
    assert first.more
    other = sqlite3.connect(db, timeout=0, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        other.execute("COMMIT")
    finally:
        other.close()
    assert not prune(retention, request, limit=2, cursor=first.cursor).more


def test_a_prune_that_grew_since_it_was_shown_removes_nothing(agents, retention, db, clock):
    """Review L4: a person confirmed a number. If more would go when the
    write starts, nothing goes."""
    plain = finished(agents, db, events=1)
    root, follow_up = triggered_chain(agents, db, clock)
    clock.advance(days=2)
    request = PruneRequest(tasks_before=before(clock, days=1))
    shown = retention.preview(SCOPE, request)
    assert (shown.tasks, shown.kept_chain) == (1, 1)
    # The chain ends between the look and the confirmation.
    held = claim(agents, follow_up)
    agents.finish(
        SCOPE,
        follow_up,
        held.lease_token,
        TaskOutcome(state="completed", execution_id="exe_2", result=ANSWER),
    )
    records = len(audit(db))
    with pytest.raises(StorageError, match=r"1 were shown.*Nothing was removed"):
        prune(retention, request, shown=shown, most_tasks=shown.tasks)
    assert agents.get_task(SCOPE, plain) is not None and agents.get_task(SCOPE, root) is not None
    assert len(audit(db)) == records
    # Fewer is fine: what was confirmed covers it. (Here: twice what a new
    # look shows.)
    again = retention.preview(SCOPE, request)
    assert prune(retention, request, shown=again.plus(again), most_tasks=4).tasks == 2


def test_a_batch_never_removes_more_tasks_than_were_shown(agents, retention, db, clock):
    """Review L4, for what changes while a prune is under way: every batch
    is told how many tasks are still covered, and leaves the rest."""
    tasks = [finished(agents, db, events=1) for _ in range(4)]
    clock.advance(days=2)
    request = PruneRequest(tasks_before=before(clock, days=1))
    first = prune(retention, request, limit=2, most_tasks=3)
    assert (first.tasks, first.more, first.beyond) == (2, True, False)
    second = prune(retention, request, limit=2, cursor=first.cursor, most_tasks=1)
    # One more was covered, and one more could go: it stays, and the result
    # says so instead of asking for another batch.
    assert (second.tasks, second.more, second.beyond) == (1, False, True)
    assert [agents.get_task(SCOPE, task_id) is None for task_id in tasks] == [
        True,
        True,
        True,
        False,
    ]
    nothing = prune(retention, request, cursor=second.cursor, most_tasks=0)
    assert (nothing.tasks, nothing.beyond, nothing.empty) == (0, True, True)
    with pytest.raises(StorageError, match="fewer than no tasks"):
        prune(retention, request, most_tasks=-1)


def test_one_task_that_cannot_be_removed_does_not_stop_the_others(agents, retention, db, clock):
    first, stuck, last = (finished(agents, db, events=1) for _ in range(3))
    # Something a later version might add: a row that points at a task. The
    # database refuses to remove that task, and only that one.
    raw(
        db,
        "CREATE TABLE later_feature (user_id TEXT, workspace_id TEXT, task_id TEXT, "
        "FOREIGN KEY (user_id, workspace_id, task_id) "
        "REFERENCES agent_tasks (user_id, workspace_id, id))",
    )
    raw(db, "INSERT INTO later_feature VALUES ('local', 'alpha', ?)", stuck)
    clock.advance(days=2)
    removed = prune(retention, PruneRequest(tasks_before=before(clock, days=1)))
    assert (removed.tasks, removed.skipped, removed.more) == (2, 1, False)
    assert agents.get_task(SCOPE, first) is None and agents.get_task(SCOPE, last) is None
    # The one that stayed stayed whole: its run and its events were put back.
    assert agents.get_task(SCOPE, stuck) is not None
    assert len(agents.list_runs(SCOPE, task_id=stuck)) == 1
    assert len(SQLiteRunLog(db).list_events(SCOPE, stuck)) == 1
    assert audit(db)[-1].data["skipped"] == 1


def test_a_stored_task_that_would_not_validate_can_still_be_pruned(agents, retention, db, clock):
    """One bad row must not stop the prune, and a prune is the one thing
    left to do with it: nothing here parses a task."""
    task_id = finished(agents, db)
    raw(db, "UPDATE agent_tasks SET created_at = 'not a date', attempts = 99 WHERE id = ?", task_id)
    with pytest.raises(StorageError):
        agents.get_task(SCOPE, task_id)
    clock.advance(days=2)
    assert prune(retention, PruneRequest(tasks_before=before(clock, days=1))).tasks == 1
    assert agents.list_tasks(SCOPE) == ()


# ================================================================ requests
def test_a_request_must_ask_for_something_and_name_a_time_zone():
    with pytest.raises(ValidationError, match="needs a moment"):
        PruneRequest()
    with pytest.raises(ValidationError, match="needs a time zone"):
        PruneRequest(tasks_before=datetime(2026, 1, 1))
    with pytest.raises(ValidationError):
        PruneRequest(tasks_before=START, agent_id="not an id")


# ================================================================ a store that only looks
def test_a_look_creates_nothing_migrates_nothing_and_cannot_write(db, agents, clock, monkeypatch):
    assert has_prunable_tables(db.with_name("missing.db")) is False
    assert not db.with_name("missing.db").exists()
    assert has_prunable_tables(db) is True
    look = SQLiteRetention(db, clock=clock, read_only=True)
    request = PruneRequest(tasks_before=clock.now)
    assert look.preview(SCOPE, request).empty
    with pytest.raises(StorageError, match="opened for reading only"):
        look.prune(SCOPE, request, actor=ACTOR, confirmation="preapproved")


def at_version(db: Path, version: int, monkeypatch) -> None:
    """A database as VANTHOR left it at ``version``, with an agent in it."""
    with monkeypatch.context() as patch:
        patch.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:version])
        patch.setattr("vanthor.memory.sqlite.LATEST_VERSION", version)
        patch.setattr("vanthor.memory.sqlite_agents.LATEST_VERSION", version)
        store = SQLiteAgentStore(db, clock=lambda: START)
        if version < OLDEST_PRUNABLE_VERSION:
            # Today's code can't write a task there (it names later
            # columns). The file's version is what the test is about.
            return
        store.create_agent(
            SCOPE,
            "a",
            AgentConfig(tools=("calculator",)),
            actor=ACTOR,
            confirmation="preapproved",
        )
        task = store.enqueue(SCOPE, "a", OBJECTIVE, actor=ACTOR)
        agent = store.get_agent(SCOPE, "a")
        assert agent is not None
        held = store.claim(SCOPE, task.id, worker="wrk_a", agent_revision=agent.revision)
        assert held is not None
        store.finish(
            SCOPE,
            task.id,
            held.lease_token,
            TaskOutcome(state="completed", execution_id="exe_1", result=ANSWER),
        )


def version(db: Path) -> int:
    return int(raw(db, "PRAGMA user_version")[0][0])


def test_a_version_9_database_is_read_as_it_is_and_gives_the_migrated_rows(db, monkeypatch):
    """The decision migration 10 owed (ADR-0020, section 12.7): a look reads
    a version 9 database with the newest statements, and sees exactly what
    it sees after the migration."""
    at_version(db, 9, monkeypatch)
    assert version(db) == 9 and LATEST_VERSION == 15
    schema = raw(db, "SELECT type, name, sql FROM sqlite_master ORDER BY name")
    reader = SQLiteAgentStore(db, read_only=True)
    seen = (
        reader.list_agents(SCOPE),
        reader.list_tasks(SCOPE),
        reader.list_runs(SCOPE),
        reader.metrics(SCOPE),
    )
    far = START + timedelta(days=1)
    look = SQLiteRetention(db, read_only=True).preview(SCOPE, PruneRequest(tasks_before=far))
    assert (look.tasks, look.runs) == (1, 1)
    # Looking left the file at version 9, table for table.
    assert version(db) == 9
    assert raw(db, "SELECT type, name, sql FROM sqlite_master ORDER BY name") == schema
    # A store that writes migrates, and then reads the same rows.
    writer = SQLiteAgentStore(db)
    assert version(db) == LATEST_VERSION
    assert seen == (
        writer.list_agents(SCOPE),
        writer.list_tasks(SCOPE),
        writer.list_runs(SCOPE),
        writer.metrics(SCOPE),
    )


@pytest.mark.parametrize("old", [7, 8])
def test_a_look_at_a_database_from_before_run_logs_says_what_to_do(db, monkeypatch, old):
    at_version(db, old, monkeypatch)
    assert old < OLDEST_PRUNABLE_VERSION
    look = SQLiteRetention(db, read_only=True)
    with pytest.raises(StorageError, match="can't be worked out for it as it is") as said:
        look.preview(SCOPE, PruneRequest(tasks_before=START))
    assert "vanthor agents run-due" in said.value.message
    assert version(db) == old


def test_a_database_from_a_newer_vanthor_is_left_alone(db, agents):
    raw(db, f"PRAGMA user_version = {LATEST_VERSION + 1}")
    with pytest.raises(StorageError, match="upgrade VANTHOR"):
        SQLiteRetention(db, read_only=True).preview(SCOPE, PruneRequest(tasks_before=START))
