"""Recorded tool calls of a task, and what the queue concludes from them
(ADR-0031; Phase 1, B10 part B).

The store is driven directly, with a clock of its own: claims, leases and
recovery are the queue's, and these tests are about what it does when a
run left a call behind whose outcome nobody knows.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from tests.unit.test_agent_store import (
    ACTOR,
    OBJECTIVE,
    SCOPE,
    Clock,
    claim_next,
    done,
    failed,
    register,
)
from vanthor.cli import effects as effects_cli
from vanthor.core.errors import StorageError
from vanthor.memory import SQLiteSecurityStore
from vanthor.memory.agents import LEASE_EXPIRED, Claim
from vanthor.memory.effects import EFFECT_UNKNOWN, EffectStart, EffectsUnreviewed
from vanthor.memory.sqlite import MIGRATIONS
from vanthor.memory.sqlite_agents import SQLiteAgentStore
from vanthor.memory.sqlite_effects import SQLiteTaskEffects


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "data" / "vanthor.db"


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def store(db: Path, clock: Clock) -> SQLiteAgentStore:
    return SQLiteAgentStore(db, clock=clock)


@pytest.fixture
def effects(db: Path, store: SQLiteAgentStore) -> SQLiteTaskEffects:
    return SQLiteTaskEffects(db)


def start(tool: str = "send", **fields: object) -> EffectStart:
    return EffectStart.model_validate(
        {"execution_id": "exe_1", "tool_call_id": "c1", "tool": tool, **fields}
    )


def claimed(store: SQLiteAgentStore, **task: object) -> Claim:
    if store.get_agent(SCOPE, "reporter") is None:
        register(store)
    # Three attempts unless a test says otherwise: these tests are about a
    # task that would be tried again.
    task.setdefault("max_attempts", 3)
    store.enqueue(SCOPE, "reporter", OBJECTIVE, actor=ACTOR, **task)  # type: ignore[arg-type]
    return claim_next(store)


def begin(effects: SQLiteTaskEffects, claim: Claim, what: EffectStart | None = None) -> int:
    return effects.begin(SCOPE, claim.task.id, claim.run, claim.lease_token, what or start())


def end(effects: SQLiteTaskEffects, claim: Claim, seq: int, **how: object) -> bool:
    return effects.end(SCOPE, claim.task.id, claim.run, claim.lease_token, seq, **how)  # type: ignore[arg-type]


def last_audit(db: Path) -> tuple[str, dict[str, object]]:
    record = SQLiteSecurityStore(db).list_records(SCOPE, limit=200)[-1]
    return record.type, dict(record.data)


# ---------------------------------------------------------------- the rows
def test_a_call_is_recorded_open_and_closed_as_answered(store, effects):
    claim = claimed(store)
    seq = begin(effects, claim)
    (row,) = effects.list_effects(SCOPE, claim.task.id)
    assert (row.run, row.seq, row.tool, row.outcome, row.ended_at) == (1, 1, "send", "open", None)
    assert row.unknown and row.unresolved  # until it is closed, nobody knows

    assert end(effects, claim, seq, answered=True) is True
    (row,) = effects.list_effects(SCOPE, claim.task.id)
    assert (row.outcome, row.code) == ("answered", "") and row.ended_at is not None
    assert not row.unknown and not row.unresolved


def test_a_call_closed_as_unknown_keeps_its_code_and_numbers_go_up(store, effects):
    claim = claimed(store)
    first, second = begin(effects, claim), begin(effects, claim, start("pay", tool_call_id="c2"))
    assert (first, second) == (1, 2)
    end(effects, claim, first, answered=False, code="tool_timeout")
    one, two = effects.list_effects(SCOPE, claim.task.id)
    assert (one.outcome, one.code, one.unresolved) == ("unknown", "tool_timeout", True)
    assert (two.tool, two.outcome) == ("pay", "open")
    # A row is closed once.
    assert end(effects, claim, first, answered=True) is False
    assert effects.list_effects(SCOPE, claim.task.id)[0].outcome == "unknown"


def test_a_safe_to_repeat_call_is_never_unresolved(store, effects):
    claim = claimed(store)
    begin(effects, claim, start("repo_write", repeat_safe=True))
    (row,) = effects.list_effects(SCOPE, claim.task.id)
    assert row.unknown and not row.unresolved


def test_a_worker_that_lost_the_task_records_and_closes_nothing(store, effects, clock):
    claim = claimed(store)
    seq = begin(effects, claim)
    with pytest.raises(StorageError, match="not this worker's any more"):
        effects.begin(SCOPE, claim.task.id, claim.run, "x" * 32, start())
    with pytest.raises(StorageError, match="not this worker's any more"):
        effects.begin(SCOPE, claim.task.id, claim.run + 1, claim.lease_token, start())
    assert effects.end(SCOPE, claim.task.id, claim.run, "x" * 32, seq, answered=True) is False

    clock.advance(10_000)
    store.recover_expired(SCOPE)
    with pytest.raises(StorageError, match="not this worker's any more"):
        begin(effects, claim)
    assert end(effects, claim, seq, answered=True) is False
    assert len(effects.list_effects(SCOPE, claim.task.id)) == 1


def test_another_workspace_sees_none_of_it(store, effects):
    from tests.unit.test_agent_store import OTHER

    claim = claimed(store)
    begin(effects, claim)
    assert effects.list_effects(OTHER, claim.task.id) == ()


def test_a_store_that_only_looks_reads_an_older_database_as_having_none(db, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:26])
        patch.setattr("vanthor.memory.sqlite.LATEST_VERSION", 26)
        patch.setattr("vanthor.memory.sqlite_agents.LATEST_VERSION", 26)
        old = SQLiteAgentStore(db)
        claim = claimed(old)
        # A worker of that version has no log to hand to a run, and its
        # queue ends a run as it always did.
        assert SQLiteTaskEffects(db).recording() is False
        assert effects_cli.claimed(SQLiteTaskEffects(db), SCOPE, claim) is None
        assert old.finish(SCOPE, claim.task.id, claim.lease_token, failed()).task.status == "queued"
    connection = sqlite3.connect(db)
    assert connection.execute("PRAGMA user_version").fetchone() == (26,)
    connection.close()
    assert SQLiteTaskEffects(db, read_only=True).list_effects(SCOPE, claim.task.id) == ()
    assert SQLiteTaskEffects(db, read_only=True).recording() is False
    # The first store that writes brings the table, and then there is a log.
    current = SQLiteTaskEffects(db)
    assert current.recording() is True
    assert isinstance(effects_cli.claimed(current, SCOPE, claim), effects_cli.ClaimedEffects)


# ---------------------------------------------------------------- the queue
def test_a_failed_run_with_attempts_left_is_tried_again_when_every_call_answered(store, effects):
    claim = claimed(store)
    end(effects, claim, begin(effects, claim), answered=True)
    finished = store.finish(SCOPE, claim.task.id, claim.lease_token, failed())
    assert finished.task.status == "queued"


@pytest.mark.parametrize("closed", [True, False])
def test_a_failed_run_that_left_a_call_without_an_answer_is_not_tried_again(
    store, effects, db, closed
):
    """With attempts left. ``closed``: the call timed out and was closed as
    unknown, or the run ended inside it and its row was never closed."""
    claim = claimed(store)
    seq = begin(effects, claim)
    if closed:
        end(effects, claim, seq, answered=False, code="tool_timeout")
    finished = store.finish(SCOPE, claim.task.id, claim.lease_token, failed())

    task = finished.task
    assert (task.status, task.error_code) == ("failed", EFFECT_UNKNOWN)
    assert task.attempts == 1 and task.max_attempts > 1
    assert "send (run 1: " in task.error_message
    assert ("tool_timeout" if closed else "the run ended while it was under way") in (
        task.error_message
    )
    assert "not tried again until a person has looked" in task.error_message
    kind, data = last_audit(db)
    assert kind == "task.finished" and data["status"] == "failed" and data["effects_unknown"] == 1
    # The run's own row keeps what the run ended with.
    (run,) = store.list_runs(SCOPE, task_id=task.id, limit=10)
    assert run.error_code == "provider_error"


def test_a_run_that_completed_is_completed_whatever_a_call_left(store, effects):
    claim = claimed(store)
    begin(effects, claim)
    finished = store.finish(SCOPE, claim.task.id, claim.lease_token, done())
    assert (finished.task.status, finished.task.error_code) == ("completed", "")


def test_a_safe_to_repeat_call_does_not_hold_a_retry(store, effects):
    claim = claimed(store)
    begin(effects, claim, start("repo_write", repeat_safe=True))
    finished = store.finish(SCOPE, claim.task.id, claim.lease_token, failed())
    assert finished.task.status == "queued"


def test_a_task_out_of_attempts_keeps_its_own_error(store, effects):
    claim = claimed(store, max_attempts=1)
    begin(effects, claim)
    finished = store.finish(SCOPE, claim.task.id, claim.lease_token, failed())
    assert (finished.task.status, finished.task.error_code) == ("failed", "provider_error")


def test_a_worker_that_died_inside_a_call_does_not_get_its_task_retried(store, effects, clock, db):
    """The handoff's "kill a worker mid-call". The process is gone: nothing
    closes the row and nothing reports the run. The lease runs out."""
    claim = claimed(store)
    begin(effects, claim)
    clock.advance(10_000)
    (lost,) = store.recover_expired(SCOPE)

    assert lost.requeued is False
    assert (lost.task.status, lost.task.error_code) == ("failed", EFFECT_UNKNOWN)
    assert "stopped reporting" in lost.task.error_message
    assert "send (run 1: the run ended while it was under way)" in lost.task.error_message
    kind, data = last_audit(db)
    assert kind == "task.lease_expired" and data["effects_unknown"] == 1
    (run,) = store.list_runs(SCOPE, task_id=lost.task.id, limit=10)
    assert run.error_code == LEASE_EXPIRED


def test_a_worker_that_died_between_calls_gets_its_task_retried_as_before(store, effects, clock):
    claim = claimed(store)
    end(effects, claim, begin(effects, claim), answered=True)
    clock.advance(10_000)
    (lost,) = store.recover_expired(SCOPE)
    assert lost.requeued is True and lost.task.error_code == LEASE_EXPIRED


# ---------------------------------------------------------------- a person
def stuck(store: SQLiteAgentStore, effects: SQLiteTaskEffects) -> str:
    claim = claimed(store)
    end(effects, claim, begin(effects, claim), answered=False, code="tool_timeout")
    return store.finish(SCOPE, claim.task.id, claim.lease_token, failed()).task.id


def test_a_retry_is_refused_until_a_person_says_they_looked(store, effects, db):
    task_id = stuck(store, effects)
    before = last_audit(db)
    with pytest.raises(EffectsUnreviewed, match="send \\(run 1: tool_timeout\\)") as refused:
        store.retry_task(SCOPE, task_id, actor=ACTOR)
    assert refused.value.code == EFFECT_UNKNOWN
    assert store.get_task(SCOPE, task_id).status == "failed"
    assert last_audit(db) == before

    task = store.retry_task(
        SCOPE, task_id, actor=ACTOR, effects_reviewed=True, confirmation="interactive"
    )
    assert task.status == "queued"
    kind, data = last_audit(db)
    assert kind == "task.requeued"
    assert (data["effects_reviewed"], data["confirmation"]) == (1, "interactive")
    (row,) = effects.list_effects(SCOPE, task_id)
    assert row.reviewed_by == ACTOR and row.reviewed_at is not None
    assert row.unknown and not row.unresolved


def test_a_reviewed_call_does_not_fail_the_next_run_again(store, effects):
    """What a person looked at is not counted a second time: the next run
    of the task is judged by its own calls."""
    task_id = stuck(store, effects)
    store.retry_task(SCOPE, task_id, actor=ACTOR, effects_reviewed=True, confirmation="interactive")
    again = claim_next(store)
    assert again.task.id == task_id and again.run == 2
    finished = store.finish(SCOPE, task_id, again.lease_token, failed())
    assert finished.task.error_code == "provider_error"


def test_a_task_with_nothing_unknown_is_retried_without_the_word(store, effects, db):
    claim = claimed(store, max_attempts=1)
    end(effects, claim, begin(effects, claim), answered=True)
    store.finish(SCOPE, claim.task.id, claim.lease_token, failed())
    task = store.retry_task(SCOPE, claim.task.id, actor=ACTOR)
    assert task.status == "queued"
    _, data = last_audit(db)
    assert "effects_reviewed" not in data and "confirmation" not in data


def test_a_task_out_of_attempts_with_an_unknown_call_needs_the_word_too(store, effects):
    claim = claimed(store, max_attempts=1)
    begin(effects, claim)
    store.finish(SCOPE, claim.task.id, claim.lease_token, failed())
    with pytest.raises(EffectsUnreviewed):
        store.retry_task(SCOPE, claim.task.id, actor=ACTOR)
