"""Triggers: the store, the firing, and what bounds a chain (ADR-0020, slice 3).

Every test here has its clock handed to it. Nothing sleeps and nothing reads
the time of day.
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
from vanthor.memory.agents import (
    MAX_CHAIN_DEPTH,
    MAX_CHAIN_TASKS,
    MAX_TRIGGERS_PER_SOURCE,
    AgentConfig,
    Claim,
    Finished,
    TaskOutcome,
    TaskRecord,
)
from vanthor.memory.sqlite import LATEST_VERSION, MIGRATIONS
from vanthor.memory.sqlite_agents import TRIGGER_ACTOR, SQLiteAgentStore
from vanthor.memory.sqlite_triggers import (
    SQLiteTriggerStore,
    has_trigger_table,
    objective_hash,
    objective_hmac,
)
from vanthor.memory.triggers import InvalidTrigger, TriggerRecord, TriggerStore

SCOPE = Scope(user_id="local", workspace_id="alpha")
OTHER = Scope(user_id="local", workspace_id="beta")
START = datetime(2026, 11, 26, 12, 7, tzinfo=UTC)
ACTOR = "os:test"
# Text that can't be part of an ID, a digest or a number.
OBJECTIVE = "ZQX-follow-up-sentinel"
SOURCE_WORDS = "QJK-source-objective-sentinel"
ANSWER = "WVY-answer-sentinel"
ERROR = "PXG-error-sentinel"


class Clock:
    def __init__(self, start: datetime = START) -> None:
        self.now = start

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
    for agent_id in ("a", "b", "c"):
        register(store, agent_id)
    return store


@pytest.fixture
def store(db: Path, clock: Clock, agents: SQLiteAgentStore) -> SQLiteTriggerStore:
    return SQLiteTriggerStore(db, clock=clock)


def register(agents: SQLiteAgentStore, agent_id: str, scope: Scope = SCOPE, **config):
    return agents.create_agent(
        scope,
        agent_id,
        AgentConfig.model_validate({"tools": ("calculator",), **config}),
        actor=ACTOR,
        confirmation="preapproved",
    )


def add(
    store: SQLiteTriggerStore,
    trigger_id: str = "ab",
    source: str = "a",
    on: str = "completed",
    target: str = "b",
    scope: Scope = SCOPE,
    **options,
) -> TriggerRecord:
    return store.create_trigger(
        scope,
        trigger_id,
        source_agent_id=source,
        on=on,  # type: ignore[arg-type]  # a wrong one is what some tests hand in
        target_agent_id=target,
        objective=options.pop("objective", OBJECTIVE),
        actor=ACTOR,
        confirmation="preapproved",
        **options,
    )


def claim_next(agents: SQLiteAgentStore, scope: Scope = SCOPE) -> Claim:
    due = agents.next_due(scope)
    assert due is not None
    agent = agents.get_agent(scope, due.agent_id)
    assert agent is not None
    claim = agents.claim(scope, due.id, worker="wrk_a", agent_revision=agent.revision)
    assert claim is not None
    return claim


def end(agents: SQLiteAgentStore, state: str = "completed", scope: Scope = SCOPE) -> Finished:
    """Run the next due task to its end."""
    claim = claim_next(agents, scope)
    if state == "completed":
        outcome = TaskOutcome(state="completed", execution_id="exe_x", result=ANSWER)
    else:
        outcome = TaskOutcome(
            state="failed", execution_id="exe_x", error_code="max_iterations", error_message=ERROR
        )
    finished = agents.finish(scope, claim.task.id, claim.lease_token, outcome)
    assert finished.accepted
    return finished


def drain(agents: SQLiteAgentStore, limit: int = 100) -> list[Finished]:
    """Complete tasks until none is due."""
    ended: list[Finished] = []
    while agents.next_due(SCOPE) is not None:
        ended.append(end(agents))
        assert len(ended) <= limit, "the chain did not end"
    return ended


def records(db: Path, scope: Scope = SCOPE):
    return list(SQLiteSecurityStore(db).list_records(scope, limit=500))


def types(db: Path, scope: Scope = SCOPE) -> list[str]:
    return [record.type for record in records(db, scope)]


def raw(db: Path, sql: str, *values: object) -> list[tuple]:
    connection = sqlite3.connect(db)
    try:
        rows = connection.execute(sql, values).fetchall()
        connection.commit()
        return rows
    finally:
        connection.close()


def task(agents: SQLiteAgentStore, task_id: str) -> TaskRecord:
    found = agents.get_task(SCOPE, task_id)
    assert found is not None
    return found


# ================================================================ the store
def test_the_store_is_a_trigger_store(store):
    assert isinstance(store, TriggerStore)
    assert store.path.name == "vanthor.db"


def test_a_trigger_is_stored_enabled_with_its_audit_record(store, db, clock):
    created = add(store, max_attempts=2)
    assert created.id == "ab" and created.status == "enabled"
    assert (created.source_agent_id, created.on, created.target_agent_id) == ("a", "completed", "b")
    assert created.objective == OBJECTIVE and created.max_attempts == 2
    assert created.fired == 0 and created.skipped == 0 and created.last_task_id == ""
    assert created.created_at == clock.now
    assert store.get_trigger(SCOPE, "ab") == created
    record = records(db)[-1]
    assert record.type == "trigger.created" and record.actor == ACTOR
    assert record.data == {
        "trigger": "ab",
        "source": "a",
        "on": "completed",
        "agent": "b",
        "status": "enabled",
        "max_attempts": 2,
        "objective_sha256": objective_hash(OBJECTIVE),
        "confirmation": "preapproved",
    }
    # The record says what was decided and never what was asked.
    assert all(OBJECTIVE not in str(entry.model_dump()) for entry in records(db))
    assert SQLiteSecurityStore(db).verify(SCOPE).ok


def test_with_the_audit_key_the_objective_digest_is_keyed(store, db):
    key = b"k" * 32
    add(store, digest_key=key)
    data = records(db)[-1].data
    assert data["objective_hmac_sha256"] == objective_hmac(key, OBJECTIVE)
    assert "objective_sha256" not in data
    assert objective_hmac(key, OBJECTIVE) != objective_hash(OBJECTIVE)
    assert objective_hmac(key, OBJECTIVE) != objective_hmac(b"j" * 32, OBJECTIVE)


def test_what_can_not_be_a_trigger_is_refused_and_nothing_is_written(store, db):
    before = len(records(db))
    with pytest.raises(StorageError, match="trigger ID"):
        add(store, "no spaces")
    with pytest.raises(StorageError, match="no agent nobody"):
        add(store, source="nobody")
    with pytest.raises(StorageError, match="no agent nobody"):
        add(store, target="nobody")
    with pytest.raises(StorageError, match="set off by one of"):
        add(store, on="cancelled")
    with pytest.raises(StorageError, match="attempts"):
        add(store, max_attempts=0)
    with pytest.raises(StorageError):
        add(store, objective="   ")
    with pytest.raises(StorageError, match="agent that sets it off"):
        add(store, source="a", target="a")
    assert store.list_stored(SCOPE) == () and len(records(db)) == before


def test_the_record_itself_refuses_a_trigger_to_its_own_agent(store):
    good = add(store)
    with pytest.raises(ValidationError, match="agent that sets it off"):
        TriggerRecord.model_validate({**good.model_dump(), "target_agent_id": "a"})
    with pytest.raises(ValidationError, match="needs an objective"):
        TriggerRecord.model_validate({**good.model_dump(), "objective": "  "})


def test_a_triggers_id_is_never_reused(store):
    add(store)
    store.disable_trigger(SCOPE, "ab", actor=ACTOR)
    with pytest.raises(StorageError, match="never reused"):
        add(store, source="b", target="c")


def test_one_agent_sets_off_only_so_many_enabled_triggers(store, db):
    for number in range(MAX_TRIGGERS_PER_SOURCE):
        add(store, f"t{number}")
    with pytest.raises(StorageError, match="disable one first"):
        add(store, "extra")
    # Another agent's triggers are counted apart.
    add(store, "from-b", source="b", target="c")
    # A disabled one does not count, and can't come back while there is no room.
    assert store.disable_trigger(SCOPE, "t0", actor=ACTOR) is True
    add(store, "extra")
    off = store.get_trigger(SCOPE, "t0")
    assert off is not None
    before = len(records(db))
    with pytest.raises(StorageError, match="disable one first"):
        store.update_trigger(
            SCOPE,
            "t0",
            expected_revision=off.revision,
            status="enabled",
            actor=ACTOR,
            confirmation="preapproved",
        )
    assert len(records(db)) == before


def test_a_trigger_is_changed_only_if_it_is_the_one_that_was_looked_at(store, db, clock):
    created = add(store)
    clock.advance(minutes=1)
    updated = store.update_trigger(
        SCOPE,
        "ab",
        expected_revision=created.revision,
        on="any",
        objective="ZQX-second",
        max_attempts=3,
        actor=ACTOR,
        confirmation="typed",
    )
    assert (updated.on, updated.objective, updated.max_attempts) == ("any", "ZQX-second", 3)
    assert updated.revision != created.revision and updated.updated_at == clock.now
    assert updated.created_at == created.created_at
    record = records(db)[-1]
    assert record.type == "trigger.changed"
    assert record.data["on"] == "any" and record.data["confirmation"] == "typed"
    assert record.data["objective_sha256"] == objective_hash("ZQX-second")
    before = len(records(db))
    with pytest.raises(StorageError, match="changed by another command"):
        store.update_trigger(
            SCOPE,
            "ab",
            expected_revision=created.revision,
            on="failed",
            actor=ACTOR,
            confirmation="typed",
        )
    with pytest.raises(StorageError, match="no trigger missing"):
        store.update_trigger(
            SCOPE, "missing", expected_revision="x", actor=ACTOR, confirmation="typed"
        )
    for bad in ({"on": "sometimes"}, {"max_attempts": 99}, {"objective": ""}):
        with pytest.raises(StorageError):
            store.update_trigger(
                SCOPE,
                "ab",
                expected_revision=updated.revision,
                actor=ACTOR,
                confirmation="typed",
                **bad,  # type: ignore[arg-type]
            )
    assert len(records(db)) == before and store.get_trigger(SCOPE, "ab") == updated


def test_disabling_and_enabling(store, db):
    created = add(store)
    assert store.disable_trigger(SCOPE, "ab", actor=ACTOR) is True
    record = records(db)[-1]
    assert record.type == "trigger.changed" and record.data["status"] == "disabled"
    assert record.data["confirmation"] == "not_required"
    # Nothing about the objective changed, so without a key there is no digest.
    assert "objective_sha256" not in record.data
    before = len(records(db))
    assert store.disable_trigger(SCOPE, "ab", actor=ACTOR) is False
    assert len(records(db)) == before
    with pytest.raises(StorageError, match="no trigger missing"):
        store.disable_trigger(SCOPE, "missing", actor=ACTOR)
    off = store.get_trigger(SCOPE, "ab")
    assert off is not None and off.status == "disabled" and off.revision != created.revision
    on = store.update_trigger(
        SCOPE,
        "ab",
        expected_revision=off.revision,
        status="enabled",
        actor=ACTOR,
        confirmation="typed",
    )
    assert on.status == "enabled"
    assert SQLiteSecurityStore(db).verify(SCOPE).ok


def test_listing_by_agent_shows_both_ends(store):
    add(store, "ab")
    add(store, "bc", source="b", target="c")
    add(store, "ca", source="c", target="a")
    assert [t.id for t in store.list_stored(SCOPE)] == ["ab", "bc", "ca"]
    assert [t.id for t in store.list_stored(SCOPE, agent_id="a")] == ["ab", "ca"]
    assert store.list_stored(SCOPE, agent_id="nobody") == ()


def test_triggers_are_isolated_by_scope(store, agents, db):
    for agent_id in ("a", "b"):
        register(agents, agent_id, OTHER)
    add(store)
    assert store.get_trigger(OTHER, "ab") is None and store.list_stored(OTHER) == ()
    with pytest.raises(StorageError, match="no trigger ab"):
        store.disable_trigger(OTHER, "ab", actor=ACTOR)
    # The same ID in another workspace is another trigger.
    add(store, scope=OTHER, objective="ZQX-other")
    # A task that ends in the other workspace sets off only that one.
    agents.enqueue(OTHER, "a", SOURCE_WORDS, actor=ACTOR)
    (fired,) = end(agents, scope=OTHER).fired
    assert agents.list_tasks(SCOPE) == ()
    follow_up = agents.get_task(OTHER, fired.task_id)
    assert follow_up is not None and follow_up.objective == "ZQX-other"
    mine = store.get_trigger(SCOPE, "ab")
    assert mine is not None and mine.fired == 0
    assert "task.enqueued" not in types(db)


# ================================================================ a row that is not valid
def test_a_row_that_is_not_valid_is_listed_and_can_be_switched_off(store, db):
    add(store)
    add(store, "bad")
    raw(db, "UPDATE agent_triggers SET target_agent_id = 'a' WHERE id = 'bad'")
    with pytest.raises(StorageError, match="not valid"):
        store.get_trigger(SCOPE, "bad")
    good, bad = (
        store.list_stored(SCOPE)[0],
        next(t for t in store.list_stored(SCOPE) if t.id == "bad"),
    )
    assert isinstance(good, TriggerRecord)
    assert isinstance(bad, InvalidTrigger)
    assert (bad.source_agent_id, bad.target_agent_id, bad.status) == ("a", "a", "enabled")
    assert store.disable_trigger(SCOPE, "bad", actor=ACTOR) is True
    record = records(db)[-1]
    assert record.type == "trigger.changed"
    assert record.data == {
        "trigger": "bad",
        "status": "disabled",
        "valid": False,
        "confirmation": "not_required",
    }
    assert store.disable_trigger(SCOPE, "bad", actor=ACTOR) is False


def test_a_row_that_is_not_valid_never_fires_and_never_stops_an_ending(store, agents, db):
    add(store, "a-bad")
    add(store, "b-good")
    raw(db, "UPDATE agent_triggers SET target_agent_id = 'a' WHERE id = 'a-bad'")
    source = agents.enqueue(SCOPE, "a", SOURCE_WORDS, actor=ACTOR)
    finished = end(agents)
    # The ending is recorded, the good trigger fired, the bad one is said.
    assert finished.task is not None and finished.task.status == "completed"
    assert [fired.trigger_id for fired in finished.fired] == ["b-good"]
    (notice,) = finished.trigger_notices
    assert (notice.trigger_id, notice.kind, notice.source_task_id) == ("a-bad", "failed", source.id)
    assert "not valid" in notice.message
    assert types(db).count("task.finished") == 1
    assert SQLiteSecurityStore(db).verify(SCOPE).ok


# ================================================================ firing
def test_a_completed_task_queues_the_follow_up_in_the_same_write(store, agents, db, clock):
    add(store, max_attempts=3)
    source = agents.enqueue(SCOPE, "a", SOURCE_WORDS, actor=ACTOR)
    clock.advance(minutes=5)
    finished = end(agents)
    (fired,) = finished.fired
    assert finished.trigger_notices == ()
    assert (fired.trigger_id, fired.source_task_id, fired.agent_id) == ("ab", source.id, "b")
    assert fired.depth == 1
    follow_up = task(agents, fired.task_id)
    assert follow_up.status == "queued" and follow_up.agent_id == "b"
    assert follow_up.objective == OBJECTIVE and follow_up.max_attempts == 3
    assert (follow_up.trigger_id, follow_up.source_task_id) == ("ab", source.id)
    assert (follow_up.chain_root, follow_up.chain_depth) == (source.id, 1)
    assert follow_up.available_at == clock.now
    # A task a person queued is the root of nothing until something follows it.
    assert (source.trigger_id, source.chain_root, source.chain_depth) == ("", "", 0)
    trigger = store.get_trigger(SCOPE, "ab")
    assert trigger is not None and trigger.fired == 1 and trigger.skipped == 0
    assert trigger.last_task_id == follow_up.id and trigger.last_fired_at == clock.now
    # Counting a firing is not a change a person made: the revision stays.
    assert trigger.revision == add_revision(db)
    finished_record, enqueued = records(db)[-2:]
    assert finished_record.type == "task.finished"
    assert enqueued.type == "task.enqueued" and enqueued.actor == TRIGGER_ACTOR
    assert enqueued.data["trigger"] == "ab" and enqueued.data["source_task"] == source.id
    assert enqueued.data["depth"] == 1 and enqueued.data["task"] == follow_up.id
    assert SQLiteSecurityStore(db).verify(SCOPE).ok


def add_revision(db: Path) -> str:
    ((revision,),) = raw(db, "SELECT revision FROM agent_triggers WHERE id = 'ab'")
    return str(revision)


def test_nothing_of_the_task_that_ended_reaches_the_follow_up(store, agents, db):
    add(store, "done", on="completed")
    add(store, "broke", on="failed", target="c")
    agents.enqueue(SCOPE, "a", SOURCE_WORDS, actor=ACTOR)
    (first,) = end(agents).fired
    agents.enqueue(SCOPE, "a", SOURCE_WORDS, actor=ACTOR)
    # The follow-up of the first is due before the second source task.
    by_agent = {t.agent_id: t for t in agents.list_tasks(SCOPE, status="queued")}
    claim = agents.claim(
        SCOPE,
        by_agent["a"].id,
        worker="wrk_a",
        agent_revision=agents.get_agent(SCOPE, "a").revision,  # type: ignore[union-attr]
    )
    assert claim is not None
    outcome = TaskOutcome(state="failed", error_code="max_iterations", error_message=ERROR)
    (second,) = agents.finish(SCOPE, claim.task.id, claim.lease_token, outcome).fired
    for fired in (first, second):
        row = raw(db, "SELECT * FROM agent_tasks WHERE id = ?", fired.task_id)[0]
        text = repr(row)
        assert OBJECTIVE in text
        for word in (SOURCE_WORDS, ANSWER, ERROR):
            assert word not in text


@pytest.mark.parametrize(
    ("on", "state", "fires"),
    [
        ("completed", "completed", True),
        ("completed", "failed", False),
        ("failed", "failed", True),
        ("failed", "completed", False),
        ("any", "completed", True),
        ("any", "failed", True),
    ],
)
def test_which_ending_sets_a_trigger_off(store, agents, on, state, fires):
    trigger = add(store, on=on)
    assert trigger.matches(state) is fires
    assert trigger.matches("cancelled") is False and trigger.matches("queued") is False
    agents.enqueue(SCOPE, "a", SOURCE_WORDS, actor=ACTOR)
    assert len(end(agents, state).fired) == (1 if fires else 0)


def test_a_task_that_goes_back_to_the_queue_has_not_ended(store, agents, clock):
    add(store, on="any")
    agents.enqueue(SCOPE, "a", SOURCE_WORDS, actor=ACTOR, max_attempts=2)
    again = end(agents, "failed")
    assert again.task is not None and again.task.status == "queued"
    assert again.fired == () and again.trigger_notices == ()
    clock.advance(days=1)
    (fired,) = end(agents, "failed").fired
    assert fired.depth == 1


def test_a_cancelled_task_sets_nothing_off(store, agents):
    add(store, on="any")
    source = agents.enqueue(SCOPE, "a", SOURCE_WORDS, actor=ACTOR)
    agents.cancel_task(SCOPE, source.id, actor=ACTOR)
    assert [t.id for t in agents.list_tasks(SCOPE)] == [source.id]
    trigger = store.get_trigger(SCOPE, "ab")
    assert trigger is not None and trigger.fired == 0 and trigger.skipped == 0


def test_a_disabled_trigger_does_not_fire_and_one_added_later_looks_only_ahead(store, agents):
    agents.enqueue(SCOPE, "a", SOURCE_WORDS, actor=ACTOR)
    assert end(agents).fired == ()
    # The task above ended before there was a trigger: it stays without one.
    add(store)
    assert agents.next_due(SCOPE) is None
    store.disable_trigger(SCOPE, "ab", actor=ACTOR)
    agents.enqueue(SCOPE, "a", SOURCE_WORDS, actor=ACTOR)
    finished = end(agents)
    assert finished.fired == () and finished.trigger_notices == ()


def test_a_trigger_fires_once_for_one_source_task_even_when_it_is_retried(store, agents, db):
    add(store, on="failed")
    source = agents.enqueue(SCOPE, "a", SOURCE_WORDS, actor=ACTOR)
    (fired,) = end(agents, "failed").fired
    agents.retry_task(SCOPE, source.id, actor=ACTOR)
    # The retried task is older than the follow-up, so it is due first.
    assert claim_next_of(agents, source.id)
    trigger = store.get_trigger(SCOPE, "ab")
    assert trigger is not None and trigger.fired == 1 and trigger.skipped == 0
    follow_ups = [t for t in agents.list_tasks(SCOPE) if t.trigger_id == "ab"]
    assert [t.id for t in follow_ups] == [fired.task_id]
    assert "trigger.skipped" not in types(db)


def claim_next_of(agents: SQLiteAgentStore, task_id: str) -> bool:
    agent = agents.get_agent(SCOPE, "a")
    assert agent is not None
    claim = agents.claim(SCOPE, task_id, worker="wrk_a", agent_revision=agent.revision)
    assert claim is not None
    outcome = TaskOutcome(state="failed", error_code="max_iterations")
    finished = agents.finish(SCOPE, task_id, claim.lease_token, outcome)
    assert finished.accepted and finished.task is not None and finished.task.status == "failed"
    return finished.fired == () and finished.trigger_notices == ()


def test_the_database_itself_refuses_a_second_task_for_one_source_task(store, agents, db):
    add(store)
    agents.enqueue(SCOPE, "a", SOURCE_WORDS, actor=ACTOR)
    (fired,) = end(agents).fired
    copy = (
        "INSERT INTO agent_tasks (user_id, workspace_id, id, agent_id, objective, status, "
        "queue_seq, attempts, max_attempts, runs, available_at, created_at, updated_at, "
        "trigger_id, source_task_id, chain_root, chain_depth) "
        "SELECT user_id, workspace_id, 'tsk_copy', agent_id, objective, status, queue_seq + 100, "
        "attempts, max_attempts, runs, available_at, created_at, updated_at, trigger_id, "
        "source_task_id, chain_root, chain_depth FROM agent_tasks WHERE id = ?"
    )
    with pytest.raises(sqlite3.IntegrityError):
        raw(db, copy, fired.task_id)


def test_a_disabled_target_agent_gets_nothing_and_it_is_recorded(store, agents, db):
    add(store)
    target = agents.get_agent(SCOPE, "b")
    assert target is not None
    agents.update_agent(
        SCOPE,
        "b",
        expected_revision=target.revision,
        status="disabled",
        actor=ACTOR,
        confirmation="preapproved",
    )
    source = agents.enqueue(SCOPE, "a", SOURCE_WORDS, actor=ACTOR)
    finished = end(agents)
    assert finished.fired == ()
    (notice,) = finished.trigger_notices
    assert notice.kind == "target_unavailable" and "disabled" in notice.message
    record = records(db)[-1]
    assert record.type == "trigger.skipped" and record.actor == TRIGGER_ACTOR
    assert record.data == {
        "trigger": "ab",
        "source_task": source.id,
        "agent": "b",
        "reason": "target_unavailable",
        "depth": 1,
    }
    trigger = store.get_trigger(SCOPE, "ab")
    assert trigger is not None and (trigger.fired, trigger.skipped) == (0, 1)
    assert [t.id for t in agents.list_tasks(SCOPE)] == [source.id]
    assert SQLiteSecurityStore(db).verify(SCOPE).ok


def test_a_task_whose_worker_died_and_that_failed_sets_off_its_trigger(store, agents, db, clock):
    add(store, on="failed")
    source = agents.enqueue(SCOPE, "a", SOURCE_WORDS, actor=ACTOR, max_attempts=2)
    claim_next(agents)
    clock.advance(hours=2)
    (first,) = agents.recover_expired(SCOPE)
    # Back in the queue: that is not an ending.
    assert first.requeued and first.fired == () and first.trigger_notices == ()
    claim_next(agents)
    clock.advance(hours=2)
    (second,) = agents.recover_expired(SCOPE)
    assert not second.requeued and second.task.status == "failed"
    (fired,) = second.fired
    assert fired.source_task_id == source.id and task(agents, fired.task_id).status == "queued"
    assert types(db)[-2:] == ["task.lease_expired", "task.enqueued"]
    assert SQLiteSecurityStore(db).verify(SCOPE).ok


# ================================================================ what bounds a chain
def test_a_loop_of_two_triggers_ends_at_the_depth_limit(store, agents, db):
    add(store, "ab", source="a", target="b")
    add(store, "ba", source="b", target="a")
    root = agents.enqueue(SCOPE, "a", SOURCE_WORDS, actor=ACTOR)
    ended = drain(agents)
    # The task a person queued, and as many follow-ups as a chain is deep.
    assert len(ended) == 1 + MAX_CHAIN_DEPTH
    tasks = sorted(agents.list_tasks(SCOPE), key=lambda t: t.chain_depth)
    assert [t.chain_depth for t in tasks] == list(range(MAX_CHAIN_DEPTH + 1))
    assert {t.chain_root for t in tasks[1:]} == {root.id}
    assert all(t.status == "completed" for t in tasks)
    assert [len(f.fired) for f in ended] == [1] * MAX_CHAIN_DEPTH + [0]
    (notice,) = ended[-1].trigger_notices
    assert notice.kind == "depth_limit" and str(MAX_CHAIN_DEPTH) in notice.message
    record = records(db)[-1]
    assert record.type == "trigger.skipped" and record.data["reason"] == "depth_limit"
    assert record.data["depth"] == MAX_CHAIN_DEPTH + 1
    assert types(db).count("trigger.skipped") == 1
    assert types(db).count("task.enqueued") == 1 + MAX_CHAIN_DEPTH
    assert SQLiteSecurityStore(db).verify(SCOPE).ok


def test_a_chain_that_fans_out_ends_at_the_size_limit(store, agents, db):
    """Three agents, each setting off the other two: 2, 4, 8 follow-ups by
    depth if nothing but depth counted."""
    for source in "abc":
        for target in "abc":
            if source != target:
                add(store, f"{source}{target}", source=source, target=target, on="any")
    root = agents.enqueue(SCOPE, "a", SOURCE_WORDS, actor=ACTOR)
    ended = drain(agents)
    follow_ups = [t for t in agents.list_tasks(SCOPE, limit=200) if t.trigger_id]
    assert len(follow_ups) == MAX_CHAIN_TASKS and len(ended) == 1 + MAX_CHAIN_TASKS
    assert {t.chain_root for t in follow_ups} == {root.id}
    assert max(t.chain_depth for t in follow_ups) <= MAX_CHAIN_DEPTH
    kinds = {notice.kind for finished in ended for notice in finished.trigger_notices}
    assert "chain_limit" in kinds and kinds <= {"chain_limit", "depth_limit"}
    skipped = [r for r in records(db) if r.type == "trigger.skipped"]
    assert skipped and sum(t.skipped for t in store.list_stored(SCOPE)) == len(skipped)  # type: ignore[union-attr]
    assert sum(t.fired for t in store.list_stored(SCOPE)) == MAX_CHAIN_TASKS  # type: ignore[union-attr]
    assert SQLiteSecurityStore(db).verify(SCOPE).ok


def test_two_chains_are_counted_apart(store, agents):
    add(store, "ab", source="a", target="b")
    add(store, "ba", source="b", target="a")
    first = agents.enqueue(SCOPE, "a", SOURCE_WORDS, actor=ACTOR)
    second = agents.enqueue(SCOPE, "a", SOURCE_WORDS, actor=ACTOR)
    drain(agents)
    for root in (first, second):
        chain = [t for t in agents.list_tasks(SCOPE) if t.chain_root == root.id]
        assert len(chain) == MAX_CHAIN_DEPTH


def test_rows_past_the_bound_on_one_agents_triggers_do_not_fire(store, agents, db):
    """The bound is checked when a trigger is stored. A row written past it
    by something else is passed over at firing time too."""
    for number in range(MAX_TRIGGERS_PER_SOURCE):
        add(store, f"t{number}")
    raw(
        db,
        "INSERT INTO agent_triggers (user_id, workspace_id, id, source_agent_id, on_status, "
        "target_agent_id, objective, status, revision, created_at, updated_at) "
        "SELECT user_id, workspace_id, 'zz-extra', source_agent_id, on_status, 'c', objective, "
        "status, 'r', created_at, updated_at FROM agent_triggers WHERE id = 't0'",
    )
    agents.enqueue(SCOPE, "a", SOURCE_WORDS, actor=ACTOR)
    fired = end(agents).fired
    assert sorted(f.trigger_id for f in fired) == [
        f"t{number}" for number in range(MAX_TRIGGERS_PER_SOURCE)
    ]


# ================================================================ together
def test_two_workers_ending_tasks_at_once_fire_each_trigger_once(store, agents, db, clock):
    add(store)
    claims = []
    for _ in range(6):
        agents.enqueue(SCOPE, "a", SOURCE_WORDS, actor=ACTOR)
    for _ in range(6):
        claims.append(claim_next(agents))
    errors: list[BaseException] = []
    fired: list[str] = []
    start = threading.Barrier(len(claims))

    def worker(claim: Claim) -> None:
        try:
            mine = SQLiteAgentStore(db, busy_timeout_seconds=30, clock=clock)
            start.wait(timeout=30)
            outcome = TaskOutcome(state="completed", result="done")
            # Twice: the second is refused, the lease is gone.
            for _ in range(2):
                finished = mine.finish(SCOPE, claim.task.id, claim.lease_token, outcome)
                fired.extend(f.source_task_id for f in finished.fired)
        except BaseException as exc:  # reported by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(claim,)) for claim in claims]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert errors == []
    assert sorted(fired) == sorted(claim.task.id for claim in claims)
    follow_ups = [t for t in agents.list_tasks(SCOPE) if t.trigger_id == "ab"]
    assert sorted(t.source_task_id for t in follow_ups) == sorted(fired)
    trigger = store.get_trigger(SCOPE, "ab")
    assert trigger is not None and trigger.fired == 6
    assert SQLiteSecurityStore(db).verify(SCOPE).ok


def test_two_commands_can_not_both_take_the_last_place(store, db, clock):
    for number in range(MAX_TRIGGERS_PER_SOURCE - 1):
        add(store, f"t{number}")
    errors: list[BaseException] = []
    refused: list[str] = []
    start = threading.Barrier(6)

    def command(number: int) -> None:
        try:
            mine = SQLiteTriggerStore(db, busy_timeout_seconds=30, clock=clock)
            start.wait(timeout=30)
            try:
                add(mine, f"last{number}")
            except StorageError as exc:
                refused.append(exc.message)
        except BaseException as exc:  # reported by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=command, args=(number,)) for number in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert errors == [] and len(refused) == 5
    assert all("disable one first" in message for message in refused)
    enabled = [t for t in store.list_stored(SCOPE) if t.status == "enabled"]
    assert len(enabled) == MAX_TRIGGERS_PER_SOURCE
    assert types(db).count("trigger.created") == MAX_TRIGGERS_PER_SOURCE


# ================================================================ the schema
def test_a_database_from_slice_2_is_migrated_and_keeps_its_tasks(db, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:8])
        patch.setattr("vanthor.memory.sqlite.LATEST_VERSION", 8)
        old = SQLiteAgentStore(db)
        register(old, "a")
        register(old, "b")
        assert raw(db, "PRAGMA user_version") == [(8,)]
        # A slice 2 task row, as slice 2 wrote it: none of the new columns.
        raw(
            db,
            "INSERT INTO agent_tasks (user_id, workspace_id, id, agent_id, objective, status, "
            "queue_seq, attempts, max_attempts, runs, available_at, created_at, updated_at) "
            "VALUES ('local', 'alpha', 'tsk_old', 'a', ?, 'queued', 1, 0, 1, 0, "
            "'2026-11-26T12:00:00.000000+00:00', '2026-11-26T12:00:00.000000+00:00', "
            "'2026-11-26T12:00:00.000000+00:00')",
            SOURCE_WORDS,
        )
        assert has_trigger_table(db) is False
    assert has_trigger_table(db) is False  # looking changes nothing
    assert raw(db, "PRAGMA user_version") == [(8,)]
    clock = Clock()
    store = SQLiteTriggerStore(db, clock=clock)
    assert raw(db, "PRAGMA user_version") == [(LATEST_VERSION,)] and LATEST_VERSION >= 9
    assert has_trigger_table(db) is True
    agents = SQLiteAgentStore(db, clock=clock)
    kept = task(agents, "tsk_old")
    assert kept.objective == SOURCE_WORDS and kept.status == "queued"
    assert (kept.trigger_id, kept.source_task_id, kept.chain_root, kept.chain_depth) == (
        "",
        "",
        "",
        0,
    )
    # And the old task sets off a trigger stored after the migration.
    add(store)
    (fired,) = end(agents).fired
    assert fired.source_task_id == "tsk_old"
    assert SQLiteSecurityStore(db).verify(SCOPE).ok


def test_there_is_no_trigger_table_where_there_is_no_database(tmp_path):
    assert has_trigger_table(tmp_path / "nothing.db") is False
