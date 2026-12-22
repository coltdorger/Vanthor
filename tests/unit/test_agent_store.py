"""The agent registry and the task queue: claims, leases and recovery (ADR-0020)."""

from __future__ import annotations

import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from vanthor.core.errors import StorageError
from vanthor.memory import Scope, SQLiteSecurityStore, SQLiteSessionStore
from vanthor.memory.agents import (
    ABANDONED,
    AGENT_BUDGET_CODE,
    BUDGET_CODE,
    CANCELLED_CODE,
    HAND_BACK_CODES,
    HANDED_BACK_TOO_OFTEN,
    LEASE_EXPIRED,
    LEASE_GRACE_SECONDS,
    MAX_HAND_BACKS,
    STOPPED_CODE,
    AgentConfig,
    AgentRegistry,
    Claim,
    Enqueued,
    TaskOutcome,
    TaskQueue,
)
from vanthor.memory.sqlite import LATEST_VERSION
from vanthor.memory.sqlite_agents import SQLiteAgentStore, config_hash, has_agent_tables

SCOPE = Scope(user_id="local", workspace_id="alpha")
OTHER = Scope(user_id="local", workspace_id="beta")
START = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)
ACTOR = "os:test"
# Text that can't be part of an ID, a digest or a number, so "it is not in
# the log" can be checked by looking for it. A task ID is random hex: any
# short run of digits turns up in one sooner or later.
OBJECTIVE = "ZQX-objective-sentinel"
ANSWER = "ZQX-answer-sentinel"


class Clock:
    def __init__(self, start: datetime = START) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "data" / "vanthor.db"


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def store(db: Path, clock: Clock) -> SQLiteAgentStore:
    return SQLiteAgentStore(db, clock=clock)


def register(
    store: SQLiteAgentStore, agent_id: str = "reporter", scope: Scope = SCOPE, **config: object
):
    return store.create_agent(
        scope,
        agent_id,
        AgentConfig.model_validate({"tools": ("calculator",), **config}),
        actor=ACTOR,
        confirmation="preapproved",
    )


def claim_next(store: SQLiteAgentStore, worker: str = "wrk_a", **options: float) -> Claim:
    due = store.next_due(SCOPE)
    assert due is not None
    agent = store.get_agent(SCOPE, due.agent_id)
    assert agent is not None
    claim = store.claim(SCOPE, due.id, worker=worker, agent_revision=agent.revision, **options)
    assert claim is not None
    return claim


def done(**fields: object) -> TaskOutcome:
    return TaskOutcome.model_validate(
        {"state": "completed", "execution_id": "exe_1", "result": ANSWER, **fields}
    )


def failed(**fields: object) -> TaskOutcome:
    return TaskOutcome.model_validate(
        {"state": "failed", "execution_id": "exe_1", "error_code": "provider_error", **fields}
    )


def audit_types(db: Path, scope: Scope = SCOPE) -> list[str]:
    return [record.type for record in SQLiteSecurityStore(db).list_records(scope, limit=200)]


def raw(db: Path, sql: str, *values: object) -> list[tuple]:
    connection = sqlite3.connect(db)
    try:
        return connection.execute(sql, values).fetchall()
    finally:
        connection.close()


# ================================================================ the registry
def test_the_store_is_a_registry_and_a_queue(store):
    assert isinstance(store, AgentRegistry) and isinstance(store, TaskQueue)


def test_an_agent_is_stored_with_its_configuration_and_an_audit_record(store, db):
    created = register(store, description="adds things", preapproved=("calculator",))
    assert created.status == "enabled" and created.config.tools == ("calculator",)
    assert store.get_agent(SCOPE, "reporter") == created
    assert [agent.id for agent in store.list_agents(SCOPE)] == ["reporter"]
    (record,) = SQLiteSecurityStore(db).list_records(SCOPE)
    assert record.type == "agent.created" and record.actor == ACTOR
    assert record.data == {
        "agent": "reporter",
        "status": "enabled",
        "tools": ["calculator"],
        "preapproved": ["calculator"],
        # Slice 4: what the agent may spend is part of what was decided.
        "budget_day": None,
        "budget_month": None,
        "config_sha256": config_hash(created.config.model_dump_json()),
        "confirmation": "preapproved",
    }


def test_an_agents_id_is_never_reused(store):
    register(store)
    with pytest.raises(StorageError, match="never reused"):
        register(store)
    with pytest.raises(StorageError, match="agent ID"):
        register(store, agent_id="not a name")


def test_an_agent_is_changed_only_from_the_revision_that_was_read(store, db):
    agent = register(store)
    disabled = store.update_agent(
        SCOPE,
        "reporter",
        expected_revision=agent.revision,
        status="disabled",
        actor=ACTOR,
        confirmation="not_required",
    )
    assert disabled.status == "disabled" and disabled.revision != agent.revision
    assert disabled.config == agent.config
    with pytest.raises(StorageError, match="changed by another command"):
        store.update_agent(
            SCOPE,
            "reporter",
            expected_revision=agent.revision,
            status="enabled",
            actor=ACTOR,
            confirmation="interactive",
        )
    with pytest.raises(StorageError, match="no agent"):
        store.update_agent(
            SCOPE, "nobody", expected_revision="", status="enabled", actor=ACTOR, confirmation="x"
        )
    assert audit_types(db) == ["agent.created", "agent.changed"]


def test_a_configuration_cannot_approve_a_tool_the_agent_does_not_have():
    with pytest.raises(ValidationError, match="not one of the agent's tools"):
        AgentConfig(tools=("calculator",), preapproved=("shell",))
    with pytest.raises(ValidationError, match="named twice"):
        AgentConfig(tools=("calculator", "calculator"))
    with pytest.raises(ValidationError, match="has an origin but is not approved"):
        AgentConfig(tools=("calculator",), preapproved_from={"calculator": "(built-in)"})
    with pytest.raises(ValidationError, match="1 to 64 characters"):
        AgentConfig(
            tools=("calculator",), preapproved=("calculator",), preapproved_from={"calculator": ""}
        )
    with pytest.raises(ValidationError):
        AgentConfig(max_iterations=1000)
    with pytest.raises(ValidationError):
        AgentConfig(timeout_seconds=36_000)


def test_agents_and_tasks_of_another_workspace_do_not_exist_here(store):
    register(store)
    task = store.enqueue(SCOPE, "reporter", "Calculate 1 plus 1", actor=ACTOR)
    assert store.get_agent(OTHER, "reporter") is None and store.list_agents(OTHER) == ()
    assert store.get_task(OTHER, task.id) is None and store.list_tasks(OTHER) == ()
    assert store.next_due(OTHER) is None and store.metrics(OTHER) == ()
    assert store.claim(OTHER, task.id, worker="wrk_b", agent_revision="x") is None
    with pytest.raises(StorageError, match="no agent"):
        store.enqueue(OTHER, "reporter", "x", actor=ACTOR)
    with pytest.raises(StorageError, match="no task"):
        store.cancel_task(OTHER, task.id, actor=ACTOR)
    # The same name in another workspace is another agent, with its own queue.
    register(store, scope=OTHER)
    assert store.next_due(OTHER) is None
    assert store.get_task(SCOPE, task.id) is not None


def test_agents_and_tasks_of_another_user_do_not_exist_here(store, db):
    """The scope is the user *and* the workspace: the same workspace name
    under another user is a different place."""
    someone_else = Scope(user_id="someone-else", workspace_id=SCOPE.workspace_id)
    register(store)
    task = store.enqueue(SCOPE, "reporter", OBJECTIVE, actor=ACTOR)
    assert store.get_agent(someone_else, "reporter") is None
    assert store.list_agents(someone_else) == () and store.list_tasks(someone_else) == ()
    assert store.get_task(someone_else, task.id) is None
    assert store.next_due(someone_else) is None and store.metrics(someone_else) == ()
    assert store.claim(someone_else, task.id, worker="wrk_b", agent_revision="x") is None
    assert store.recover_expired(someone_else) == ()
    with pytest.raises(StorageError, match="no task"):
        store.retry_task(someone_else, task.id, actor=ACTOR)
    # What the other user does with the same names stays theirs.
    register(store, scope=someone_else)
    theirs = store.enqueue(someone_else, "reporter", "theirs", actor=ACTOR)
    claim = claim_next(store)
    assert claim.task.id == task.id
    assert store.finish(someone_else, task.id, claim.lease_token, done()).accepted is False
    assert store.heartbeat(someone_else, task.id, claim.lease_token) is False
    assert store.finish(SCOPE, task.id, claim.lease_token, done()).accepted is True
    assert store.get_task(someone_else, theirs.id).status == "queued"
    assert [run.task_id for run in store.list_runs(SCOPE)] == [task.id]
    assert store.list_runs(someone_else) == ()
    assert audit_types(db, someone_else) == ["agent.created", "task.enqueued"]


def test_a_stored_agent_that_is_not_valid_is_an_error_not_a_default(store, db):
    register(store)
    connection = sqlite3.connect(db)
    connection.execute("UPDATE agents SET config = ?", ('{"tools": ["calculator"], "x": 1}',))
    connection.commit()
    connection.close()
    with pytest.raises(StorageError, match="not valid"):
        store.get_agent(SCOPE, "reporter")
    with pytest.raises(StorageError, match="not valid"):
        store.enqueue(SCOPE, "reporter", "x", actor=ACTOR)


# ================================================================ the queue
def test_tasks_are_claimed_first_in_first_out_when_their_time_has_come(store, clock):
    register(store)
    first = store.enqueue(SCOPE, "reporter", "one", actor=ACTOR)
    later = store.enqueue(
        SCOPE, "reporter", "later", actor=ACTOR, available_at=START + timedelta(hours=1)
    )
    third = store.enqueue(SCOPE, "reporter", "three", actor=ACTOR)
    assert first.status == "queued" and first.attempts == 0 and first.max_attempts == 1
    assert claim_next(store).task.id == first.id
    assert claim_next(store).task.id == third.id
    assert store.next_due(SCOPE) is None
    clock.advance(3600)
    assert claim_next(store).task.id == later.id


def test_a_worker_can_pass_over_agents_it_could_not_set_up(store, clock):
    register(store, "first")
    register(store, "second")
    one = store.enqueue(SCOPE, "first", "one", actor=ACTOR)
    two = store.enqueue(SCOPE, "second", "two", actor=ACTOR)
    three = store.enqueue(SCOPE, "first", "three", actor=ACTOR)
    assert store.next_due(SCOPE).id == one.id
    assert store.next_due(SCOPE, skip_agents={"first"}).id == two.id
    assert store.next_due(SCOPE, skip_agents={"second"}).id == one.id
    assert store.next_due(SCOPE, skip_agents={"first", "second"}) is None
    assert store.next_due(SCOPE, agent_id="first", skip_agents={"first"}) is None
    # Passing over changes nothing: the tasks are where they were.
    assert [task.id for task in store.list_tasks(SCOPE, status="queued")] == [
        three.id,
        two.id,
        one.id,
    ]


def test_a_start_time_that_has_no_utc_form_is_refused(store):
    """Year 9999 at UTC-12 is year 10000 in UTC. It used to escape as an
    OverflowError from the timestamp conversion."""
    from datetime import timezone

    register(store)
    for moment in (
        datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone(timedelta(hours=-12))),
        datetime(1, 1, 1, 0, 0, 0, tzinfo=timezone(timedelta(hours=14))),
    ):
        with pytest.raises(StorageError, match="expressible in UTC"):
            store.enqueue(SCOPE, "reporter", "x", actor=ACTOR, available_at=moment)
    assert store.list_tasks(SCOPE) == ()
    # The last moment that does have one is accepted.
    edge = datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC)
    assert (
        store.enqueue(SCOPE, "reporter", "x", actor=ACTOR, available_at=edge).available_at == edge
    )


def test_enqueue_refuses_what_could_not_be_run(store):
    register(store, max_attempts=3)
    assert store.enqueue(SCOPE, "reporter", "x", actor=ACTOR).max_attempts == 3
    assert store.enqueue(SCOPE, "reporter", "x", actor=ACTOR, max_attempts=2).max_attempts == 2
    for objective, options, message in (
        ("  ", {}, "needs an objective"),
        ("x" * 20_001, {}, "must fit"),
        ("x", {"max_attempts": 0}, "attempts"),
        ("x", {"max_attempts": 11}, "attempts"),
        ("x", {"available_at": datetime(2026, 11, 27)}, "time zone"),
    ):
        with pytest.raises(StorageError, match=message):
            store.enqueue(SCOPE, "reporter", objective, actor=ACTOR, **options)
    with pytest.raises(StorageError, match="no agent"):
        store.enqueue(SCOPE, "nobody", "x", actor=ACTOR)


def test_a_disabled_agents_tasks_stay_queued_and_are_not_claimed(store):
    agent = register(store)
    register(store, agent_id="other")
    task = store.enqueue(SCOPE, "reporter", "one", actor=ACTOR)
    theirs = store.enqueue(SCOPE, "other", "two", actor=ACTOR)
    store.update_agent(
        SCOPE,
        "reporter",
        expected_revision=agent.revision,
        status="disabled",
        actor=ACTOR,
        confirmation="not_required",
    )
    # The disabled agent's task is skipped, not in the way of the next one.
    due = store.next_due(SCOPE)
    assert due is not None and due.id == theirs.id
    assert store.next_due(SCOPE, agent_id="reporter") is None
    assert store.claim(SCOPE, task.id, worker="wrk_a", agent_revision=agent.revision) is None
    stored = store.get_task(SCOPE, task.id)
    assert stored is not None and stored.status == "queued" and stored.attempts == 0


def test_a_claim_is_refused_when_the_agent_changed_since_it_was_looked_at(store):
    agent = register(store)
    task = store.enqueue(SCOPE, "reporter", "one", actor=ACTOR)
    changed = store.update_agent(
        SCOPE,
        "reporter",
        expected_revision=agent.revision,
        config=AgentConfig(tools=()),
        actor=ACTOR,
        confirmation="interactive",
    )
    assert store.claim(SCOPE, task.id, worker="wrk_a", agent_revision=agent.revision) is None
    claim = store.claim(SCOPE, task.id, worker="wrk_a", agent_revision=changed.revision)
    assert claim is not None and claim.agent.config.tools == ()


def test_a_claim_records_who_holds_the_task_and_until_when(store, db):
    register(store, timeout_seconds=600)
    store.enqueue(SCOPE, "reporter", "one", actor=ACTOR)
    claim = claim_next(store, lease_seconds=30)
    task = claim.task
    assert task.status == "running" and task.attempts == 1 and task.runs == 1 and claim.run == 1
    assert task.lease_owner == "wrk_a" and task.started_at == START
    assert task.lease_expires_at == START + timedelta(seconds=30)
    assert len(claim.lease_token) == 32
    (run,) = store.list_runs(SCOPE)
    assert (run.outcome, run.worker, run.finished_at) == ("running", "wrk_a", None)
    record = SQLiteSecurityStore(db).list_records(SCOPE)[-1]
    assert record.type == "task.claimed" and record.actor == "worker"
    assert record.data["task"] == task.id and record.data["worker"] == "wrk_a"
    # The token names the claim. It is not in the log and not in any record.
    assert claim.lease_token not in str(record.data) and claim.lease_token not in str(task)
    for bad in ({"lease_seconds": 1}, {"lease_seconds": 7200}, {"worker": "two words"}):
        options = {"worker": "wrk_b", "agent_revision": claim.agent.revision, **bad}
        with pytest.raises(StorageError):
            store.claim(SCOPE, task.id, **options)


def test_only_one_of_many_workers_gets_a_task(store, db, clock):
    agent = register(store)
    task = store.enqueue(SCOPE, "reporter", "one", actor=ACTOR)
    won: list[Claim] = []
    errors: list[BaseException] = []
    start = threading.Barrier(8)

    def worker(number: int) -> None:
        try:
            mine = SQLiteAgentStore(db, busy_timeout_seconds=30, clock=clock)
            start.wait(timeout=30)
            claim = mine.claim(
                SCOPE, task.id, worker=f"wrk_{number}", agent_revision=agent.revision
            )
            if claim is not None:
                won.append(claim)
        except BaseException as exc:  # reported by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(number,)) for number in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert errors == []
    assert len(won) == 1
    stored = store.get_task(SCOPE, task.id)
    assert stored is not None and stored.attempts == 1 and stored.runs == 1
    assert len(store.list_runs(SCOPE)) == 1
    assert audit_types(db).count("task.claimed") == 1
    assert SQLiteSecurityStore(db).verify(SCOPE).ok


# ================================================================ leases
def test_a_heartbeat_extends_the_lease_of_the_worker_that_holds_it(store, clock):
    register(store, timeout_seconds=600)
    store.enqueue(SCOPE, "reporter", "one", actor=ACTOR)
    claim = claim_next(store, lease_seconds=30)
    clock.advance(20)
    assert store.heartbeat(SCOPE, claim.task.id, claim.lease_token, lease_seconds=30) is True
    task = store.get_task(SCOPE, claim.task.id)
    assert task is not None and task.lease_expires_at == START + timedelta(seconds=50)
    assert store.heartbeat(SCOPE, claim.task.id, "0" * 32, lease_seconds=30) is False
    assert store.heartbeat(SCOPE, claim.task.id, "", lease_seconds=30) is False
    assert store.heartbeat(OTHER, claim.task.id, claim.lease_token, lease_seconds=30) is False
    assert store.heartbeat(SCOPE, "tsk_none", claim.lease_token, lease_seconds=30) is False
    clock.advance(25)
    assert store.recover_expired(SCOPE) == ()  # extended: nothing to take back


def test_a_lease_cannot_be_extended_past_the_agents_time_limit(store, clock):
    """A worker that hangs keeps beating. The task must still come back."""
    register(store, timeout_seconds=100)
    store.enqueue(SCOPE, "reporter", "one", actor=ACTOR)
    claim = claim_next(store, lease_seconds=60)
    hard_end = START + timedelta(seconds=100 + LEASE_GRACE_SECONDS)
    for _ in range(3):
        clock.advance(50)
        assert store.heartbeat(SCOPE, claim.task.id, claim.lease_token, lease_seconds=60) is True
    task = store.get_task(SCOPE, claim.task.id)
    assert task is not None and task.lease_expires_at == hard_end
    clock.advance(10)  # now at the hard end
    assert store.heartbeat(SCOPE, claim.task.id, claim.lease_token, lease_seconds=60) is False
    (lost,) = store.recover_expired(SCOPE)
    assert lost.task.id == claim.task.id


def test_a_short_time_limit_shortens_the_first_lease_too(store):
    register(store, timeout_seconds=5)
    store.enqueue(SCOPE, "reporter", "one", actor=ACTOR)
    claim = claim_next(store, lease_seconds=3600)
    assert claim.task.lease_expires_at == START + timedelta(seconds=5 + LEASE_GRACE_SECONDS)


# ================================================================ finishing
def test_a_completed_run_completes_the_task_and_keeps_its_answer(store, db, clock):
    register(store)
    store.enqueue(SCOPE, "reporter", OBJECTIVE, actor=ACTOR)
    claim = claim_next(store)
    clock.advance(2)
    finished = store.finish(
        SCOPE,
        claim.task.id,
        claim.lease_token,
        done(iterations=2, tool_calls=1, model_calls=2, input_tokens=192, output_tokens=16),
    )
    task = finished.task
    assert finished.accepted and task is not None and task.status == "completed"
    assert task.result == ANSWER and task.execution_id == "exe_1" and task.error_code == ""
    assert task.finished_at == START + timedelta(seconds=2)
    assert task.lease_owner == "" and task.lease_expires_at is None
    (run,) = store.list_runs(SCOPE)
    assert (run.outcome, run.counted, run.seconds) == ("completed", True, 2.0)
    assert (run.model_calls, run.tool_calls, run.input_tokens) == (2, 1, 192)
    record = SQLiteSecurityStore(db).list_records(SCOPE)[-1]
    assert record.type == "task.finished" and record.execution_id == "exe_1"
    assert record.data == {
        "task": task.id,
        "agent": "reporter",
        "run": 1,
        "state": "completed",
        "counted": True,
        "status": "completed",
    }
    # The answer and the objective are not in the log: in no record, in no field.
    assert task.objective == OBJECTIVE
    everything = "".join(
        record.model_dump_json() for record in SQLiteSecurityStore(db).list_records(SCOPE)
    )
    assert task.id in everything and "ZQX" not in everything
    assert store.next_due(SCOPE) is None


def test_a_run_that_did_not_complete_fails_a_task_with_one_attempt(store):
    register(store)
    store.enqueue(SCOPE, "reporter", "one", actor=ACTOR)
    claim = claim_next(store)
    outcome = failed(error_message="the provider said no", result="half an answer")
    task = store.finish(SCOPE, claim.task.id, claim.lease_token, outcome).task
    assert task is not None and task.status == "failed" and task.attempts == 1
    assert (task.error_code, task.error_message) == ("provider_error", "the provider said no")
    # Only a completed run has an answer.
    assert task.result is None and task.finished_at is not None
    assert store.next_due(SCOPE) is None  # not run again without a person


def test_a_task_with_attempts_left_goes_back_to_the_queue_and_waits(store, clock):
    register(store)
    store.enqueue(SCOPE, "reporter", "one", actor=ACTOR, max_attempts=2)
    claim = claim_next(store)
    task = store.finish(
        SCOPE, claim.task.id, claim.lease_token, failed(), retry_delay_seconds=300
    ).task
    assert task is not None and task.status == "queued" and task.attempts == 1
    assert task.available_at == START + timedelta(seconds=300) and task.finished_at is None
    assert store.next_due(SCOPE) is None
    clock.advance(300)
    second = claim_next(store, worker="wrk_b")
    assert second.run == 2 and second.task.attempts == 2
    assert second.lease_token != claim.lease_token
    task = store.finish(SCOPE, second.task.id, second.lease_token, failed()).task
    assert task is not None and task.status == "failed" and task.attempts == 2
    assert [run.outcome for run in store.list_runs(SCOPE)] == ["failed", "failed"]
    with pytest.raises(StorageError, match="retry delay"):
        store.finish(SCOPE, "x", "y", failed(), retry_delay_seconds=-1)


@pytest.mark.parametrize("attempted", [True, False])
def test_an_outcome_that_is_final_ends_a_task_that_has_attempts_left(store, attempted):
    """ADR-0022, decision 66. A run refused for a reason another attempt
    can't change (a checkout that moved, a switch that is off) is not
    queued again, however many attempts its task was given."""
    register(store)
    store.enqueue(SCOPE, "reporter", "one", actor=ACTOR, max_attempts=3)
    claim = claim_next(store)
    outcome = failed(error_code="forge_checkout_moved", final=True, attempted=attempted)
    task = store.finish(
        SCOPE, claim.task.id, claim.lease_token, outcome, retry_delay_seconds=300
    ).task
    assert task is not None and task.status == "failed" and task.finished_at is not None
    assert task.error_code == "forge_checkout_moved"
    assert store.next_due(SCOPE) is None
    # Not final is the default, and what every other caller gets.
    assert TaskOutcome(state="failed").final is False


def test_a_run_that_never_called_a_model_is_handed_back_and_not_counted(store, clock):
    register(store)
    store.enqueue(SCOPE, "reporter", "one", actor=ACTOR)
    claim = claim_next(store)
    outcome = TaskOutcome(
        state="budget_exhausted",
        execution_id="exe_1",
        attempted=False,
        error_code="workspace_budget",
    )
    task = store.finish(
        SCOPE, claim.task.id, claim.lease_token, outcome, retry_delay_seconds=60
    ).task
    # One attempt allowed, and it still has it: nothing was done.
    assert task is not None and task.status == "queued" and task.attempts == 0 and task.runs == 1
    assert task.available_at == START + timedelta(seconds=60)
    (run,) = store.list_runs(SCOPE)
    assert (run.outcome, run.counted) == ("budget_exhausted", False)
    clock.advance(60)
    again = claim_next(store)
    assert again.run == 2 and again.task.attempts == 1
    assert store.finish(SCOPE, again.task.id, again.lease_token, done()).accepted
    (metrics,) = store.metrics(SCOPE)
    assert (metrics.runs, metrics.completed, metrics.handed_back) == (1, 1, 1)


@pytest.mark.parametrize(
    ("state", "code"),
    [
        ("failed", "storage_error"),
        ("failed", "embedding_error"),
        ("failed", "session_conflict"),
        ("timed_out", "timeout"),
        ("failed", ""),
    ],
)
def test_ending_early_for_a_reason_that_does_not_pass_is_a_counted_attempt(store, state, code):
    """Only the budget, the stop file and a cancellation hand a task back.
    Anything else that ended before the first model call would end the same
    way next time: it uses the attempt, and a task with one attempt fails."""
    register(store)
    store.enqueue(SCOPE, "reporter", "one", actor=ACTOR)
    claim = claim_next(store)
    outcome = TaskOutcome(state=state, execution_id="exe_1", attempted=False, error_code=code)
    finished = store.finish(SCOPE, claim.task.id, claim.lease_token, outcome)
    task = finished.task
    assert finished.accepted and finished.handed_back is False and task is not None
    assert (task.status, task.attempts, task.hand_backs) == ("failed", 1, 0)
    (run,) = store.list_runs(SCOPE)
    assert run.counted is True and run.error_code == code
    assert store.next_due(SCOPE) is None


@pytest.mark.parametrize("code", sorted(HAND_BACK_CODES))
def test_each_passing_cause_hands_a_task_back(store, code):
    register(store)
    store.enqueue(SCOPE, "reporter", "one", actor=ACTOR)
    claim = claim_next(store)
    outcome = TaskOutcome(state="cancelled", execution_id="exe_1", attempted=False, error_code=code)
    finished = store.finish(SCOPE, claim.task.id, claim.lease_token, outcome)
    assert finished.handed_back is True and finished.task is not None
    assert (finished.task.status, finished.task.attempts, finished.task.hand_backs) == (
        "queued",
        0,
        1,
    )
    # The same cause after a model call is an attempt: something was done.
    claim = store.claim(SCOPE, claim.task.id, worker="wrk_a", agent_revision=claim.agent.revision)
    assert claim is None  # it waits first


def test_the_hand_back_codes_are_the_runtimes_own():
    """memory/ can't import the runtime, so the codes are written out there.
    This is what keeps the two from drifting apart."""
    from vanthor.core.errors import AgentBudgetExceeded, BudgetExceeded
    from vanthor.runtime import agent as runtime

    assert BudgetExceeded.code == BUDGET_CODE
    assert STOPPED_CODE == runtime.STOPPED
    # Slice 4 added the fourth: an agent's own budget refuses a run before
    # its first model call exactly as the workspace's does, under its own
    # code, and the runtime ends both the same way (one is a kind of the
    # other).
    assert AgentBudgetExceeded.code == AGENT_BUDGET_CODE
    assert issubclass(AgentBudgetExceeded, BudgetExceeded)
    # ADR-0022, section 18.12, added two for a task that is a stage of an
    # engineering assignment: the rest of its cost limit is held by a run
    # that has not ended (M1), and whether the task is a stage's could not
    # be read (L4). Both pass by themselves, and neither is the runtime's:
    # the ledger raises the first and the worker's stage look the second.
    from vanthor.cli.forge_run import NotRun
    from vanthor.core.errors import AssignmentBudgetExceeded, AssignmentBudgetHeld

    assert issubclass(AssignmentBudgetHeld, BudgetExceeded)
    assert NotRun("unconfirmed", "", hand_back=True).code == "forge_unconfirmed"
    assert {
        BudgetExceeded.code,
        AgentBudgetExceeded.code,
        runtime.STOPPED,
        "cancelled",
        AssignmentBudgetHeld.code,
        "forge_unconfirmed",
    } == HAND_BACK_CODES
    # The limit itself, reached by what was spent, is never handed back.
    assert AssignmentBudgetExceeded.code not in HAND_BACK_CODES


def test_a_task_is_handed_back_a_bounded_number_of_times_and_waits_longer_each_time(
    store, db, clock
):
    """A run that can never start must not be claimed forever: every claim
    is two audit records and a run row."""
    register(store)
    task_id = store.enqueue(SCOPE, "reporter", "one", actor=ACTOR).id
    refused = TaskOutcome(
        state="budget_exhausted", execution_id="", attempted=False, error_code=BUDGET_CODE
    )
    waits: list[float] = []
    for number in range(1, MAX_HAND_BACKS + 1):
        claim = claim_next(store)
        finished = store.finish(SCOPE, task_id, claim.lease_token, refused, retry_delay_seconds=60)
        task = finished.task
        assert finished.handed_back is True and task is not None
        assert (task.attempts, task.hand_backs, task.runs) == (0, number, number)
        if number < MAX_HAND_BACKS:
            assert task.status == "queued" and store.next_due(SCOPE) is None
            waits.append((task.available_at - clock.now).total_seconds())
            clock.now = task.available_at
    assert waits == [60 * 2**n for n in range(MAX_HAND_BACKS - 1)]
    assert task.status == "failed" and task.error_code == HANDED_BACK_TOO_OFTEN
    assert f"handed back {MAX_HAND_BACKS} times" in task.error_message
    assert BUDGET_CODE in task.error_message and task.finished_at == clock.now
    clock.advance(10 * 24 * 3600)
    assert store.next_due(SCOPE) is None  # it stays failed
    runs = store.list_runs(SCOPE)
    assert len(runs) == MAX_HAND_BACKS and not any(run.counted for run in runs)
    # The run row keeps the cause, the task says what became of it.
    assert {run.error_code for run in runs} == {BUDGET_CODE}
    types = audit_types(db)
    assert types.count("task.claimed") == types.count("task.finished") == MAX_HAND_BACKS
    last = SQLiteSecurityStore(db).list_records(SCOPE)[-1]
    assert last.data["status"] == "failed" and last.data["counted"] is False

    # A person's retry starts the count again.
    retried = store.retry_task(SCOPE, task_id, actor=ACTOR)
    assert (retried.status, retried.hand_backs, retried.attempts) == ("queued", 0, 0)
    claim = claim_next(store)
    assert store.finish(SCOPE, task_id, claim.lease_token, done()).accepted
    assert SQLiteSecurityStore(db).verify(SCOPE).ok


def test_the_wait_after_a_hand_back_never_exceeds_a_week(store, clock):
    register(store)
    task_id = store.enqueue(SCOPE, "reporter", "one", actor=ACTOR).id
    refused = TaskOutcome(state="cancelled", attempted=False, error_code=STOPPED_CODE)
    week = 7 * 24 * 3600
    for _ in range(3):
        claim = claim_next(store)
        task = store.finish(
            SCOPE, task_id, claim.lease_token, refused, retry_delay_seconds=week / 2
        ).task
        assert task is not None
        assert (task.available_at - clock.now).total_seconds() <= week
        clock.now = task.available_at
    assert (task.available_at - (clock.now - timedelta(seconds=week))).total_seconds() == week


def test_a_counted_attempt_does_not_reset_or_use_the_hand_backs(store, clock):
    register(store, max_attempts=2)
    task_id = store.enqueue(SCOPE, "reporter", "one", actor=ACTOR).id
    claim = claim_next(store)
    refused = TaskOutcome(state="cancelled", attempted=False, error_code=CANCELLED_CODE)
    store.finish(SCOPE, task_id, claim.lease_token, refused, retry_delay_seconds=0)
    claim = claim_next(store)
    task = store.finish(SCOPE, task_id, claim.lease_token, failed(), retry_delay_seconds=0).task
    assert task is not None and (task.status, task.attempts, task.hand_backs) == ("queued", 1, 1)
    # A cancellation after a model call is an attempt, not a hand-back.
    claim = claim_next(store)
    late = TaskOutcome(state="cancelled", attempted=True, error_code=CANCELLED_CODE)
    finished = store.finish(SCOPE, task_id, claim.lease_token, late)
    assert finished.handed_back is False and finished.task is not None
    assert (finished.task.status, finished.task.attempts) == ("failed", 2)


def test_recovery_keeps_the_count_of_hand_backs(store, clock):
    register(store, max_attempts=2)
    task_id = store.enqueue(SCOPE, "reporter", "one", actor=ACTOR).id
    claim = claim_next(store)
    refused = TaskOutcome(state="cancelled", attempted=False, error_code=STOPPED_CODE)
    store.finish(SCOPE, task_id, claim.lease_token, refused, retry_delay_seconds=0)
    claim_next(store)
    clock.advance(3600)
    (recovered,) = store.recover_expired(SCOPE)
    assert recovered.requeued and recovered.task.hand_backs == 1 and recovered.task.attempts == 1


def test_a_report_with_the_wrong_token_changes_nothing(store):
    register(store)
    store.enqueue(SCOPE, "reporter", "one", actor=ACTOR)
    claim = claim_next(store)
    for token in ("0" * 32, "", claim.lease_token + "0"):
        refused = store.finish(SCOPE, claim.task.id, token, done())
        assert refused.accepted is False
        assert refused.task is not None and refused.task.status == "running"
    assert store.finish(OTHER, claim.task.id, claim.lease_token, done()).accepted is False
    missing = store.finish(SCOPE, "tsk_none", claim.lease_token, done())
    assert missing.accepted is False and missing.task is None
    assert store.finish(SCOPE, claim.task.id, claim.lease_token, done()).accepted is True
    # The same report a second time: the claim is over.
    assert store.finish(SCOPE, claim.task.id, claim.lease_token, failed()).accepted is False
    task = store.get_task(SCOPE, claim.task.id)
    assert task is not None and task.status == "completed"


# ================================================================ recovery
def test_a_task_whose_worker_died_is_failed_visibly_when_it_had_one_attempt(store, db, clock):
    register(store)
    store.enqueue(SCOPE, "reporter", "one", actor=ACTOR)
    claim_next(store, lease_seconds=30)
    clock.advance(29)
    assert store.recover_expired(SCOPE) == ()  # its lease has not run out
    clock.advance(1)
    (lost,) = store.recover_expired(SCOPE)
    assert lost.requeued is False and lost.worker == "wrk_a"
    task = lost.task
    assert task.status == "failed" and task.error_code == LEASE_EXPIRED and task.attempts == 1
    assert "not known" in task.error_message and task.lease_owner == ""
    (run,) = store.list_runs(SCOPE)
    assert (run.outcome, run.error_code, run.counted) == (ABANDONED, LEASE_EXPIRED, True)
    record = SQLiteSecurityStore(db).list_records(SCOPE)[-1]
    assert record.type == "task.lease_expired" and record.data["status"] == "failed"
    # Never run a second time by accident: it is not due, for anyone.
    assert store.next_due(SCOPE) is None
    assert store.recover_expired(SCOPE) == ()


def test_a_task_with_attempts_left_is_requeued_and_run_by_another_worker(store, clock):
    register(store)
    store.enqueue(SCOPE, "reporter", "one", actor=ACTOR, max_attempts=2)
    first = claim_next(store, lease_seconds=30)
    clock.advance(31)
    (lost,) = store.recover_expired(SCOPE)
    assert lost.requeued is True and lost.task.status == "queued" and lost.task.attempts == 1
    second = claim_next(store, worker="wrk_b", lease_seconds=30)
    assert second.run == 2 and second.task.attempts == 2

    # The first worker was only slow. Its report arrives now, and is refused:
    # the task belongs to the second worker.
    late = store.finish(SCOPE, first.task.id, first.lease_token, done(result="stale"))
    assert late.accepted is False
    assert late.task is not None and late.task.lease_owner == "wrk_b"
    assert store.heartbeat(SCOPE, first.task.id, first.lease_token) is False

    finished = store.finish(SCOPE, second.task.id, second.lease_token, done(result="fresh"))
    assert finished.accepted and finished.task is not None and finished.task.result == "fresh"
    assert [(run.run, run.outcome) for run in store.list_runs(SCOPE)] == [
        (2, "completed"),
        (1, ABANDONED),
    ]


def test_recovery_takes_back_every_expired_task_and_no_living_one(store, clock):
    register(store, timeout_seconds=600)
    for objective in ("one", "two", "three"):
        store.enqueue(SCOPE, "reporter", objective, actor=ACTOR)
    dead = [claim_next(store, lease_seconds=30), claim_next(store, lease_seconds=30)]
    clock.advance(20)
    alive = claim_next(store, worker="wrk_b", lease_seconds=30)
    clock.advance(15)
    recovered = store.recover_expired(SCOPE)
    assert [item.task.id for item in recovered] == [claim.task.id for claim in dead]
    still = store.get_task(SCOPE, alive.task.id)
    assert still is not None and still.status == "running"
    assert store.recover_expired(OTHER) == ()


# ================================================================ a person's remedies
def test_only_a_queued_task_can_be_cancelled(store, db):
    register(store)
    queued = store.enqueue(SCOPE, "reporter", "one", actor=ACTOR)
    running = store.enqueue(SCOPE, "reporter", "two", actor=ACTOR)
    cancelled = store.cancel_task(SCOPE, queued.id, actor=ACTOR)
    assert cancelled.status == "cancelled" and cancelled.finished_at == START
    assert claim_next(store).task.id == running.id
    with pytest.raises(StorageError, match="vanthor stop"):
        store.cancel_task(SCOPE, running.id, actor=ACTOR)
    with pytest.raises(StorageError, match="only a queued task"):
        store.cancel_task(SCOPE, queued.id, actor=ACTOR)
    with pytest.raises(StorageError, match="no task"):
        store.cancel_task(SCOPE, "tsk_none", actor=ACTOR)
    assert audit_types(db).count("task.cancelled") == 1


def test_a_person_can_give_a_failed_task_one_more_attempt(store, db):
    register(store)
    store.enqueue(SCOPE, "reporter", "one", actor=ACTOR)
    claim = claim_next(store)
    store.finish(SCOPE, claim.task.id, claim.lease_token, failed())
    with pytest.raises(StorageError, match="only a failed or cancelled"):
        store.retry_task(SCOPE, store.enqueue(SCOPE, "reporter", "x", actor=ACTOR).id, actor=ACTOR)
    retried = store.retry_task(SCOPE, claim.task.id, actor=ACTOR)
    assert retried.status == "queued" and retried.attempts == 1 and retried.max_attempts == 2
    assert retried.finished_at is None
    second = store.claim(SCOPE, claim.task.id, worker="wrk_a", agent_revision=claim.agent.revision)
    assert second is not None and second.run == 2
    store.finish(SCOPE, second.task.id, second.lease_token, done())
    with pytest.raises(StorageError, match="completed"):
        store.retry_task(SCOPE, claim.task.id, actor=ACTOR)
    assert audit_types(db).count("task.requeued") == 1
    assert SQLiteSecurityStore(db).verify(SCOPE).ok


# ================================================================ history and metrics
def test_metrics_add_up_an_agents_runs(store, clock):
    register(store)
    register(store, agent_id="idle")
    for _ in range(4):
        store.enqueue(SCOPE, "reporter", "x", actor=ACTOR, max_attempts=1)
    usage = {"iterations": 2, "tool_calls": 1, "model_calls": 2, "input_tokens": 100}
    first = claim_next(store)
    clock.advance(2)
    store.finish(
        SCOPE,
        first.task.id,
        first.lease_token,
        done(currency="USD", cost=Decimal("0.10"), output_tokens=10, **usage),
    )
    second = claim_next(store)
    clock.advance(4)
    store.finish(
        SCOPE,
        second.task.id,
        second.lease_token,
        failed(currency="USD", cost=Decimal("0.05"), **usage),
    )
    third = claim_next(store)
    store.finish(SCOPE, third.task.id, third.lease_token, failed(currency="USD", **usage))
    claim_next(store, lease_seconds=30)
    clock.advance(31)
    store.recover_expired(SCOPE)
    store.enqueue(SCOPE, "reporter", "x", actor=ACTOR)
    claim_next(store)

    reporter, idle = (store.metrics(SCOPE, agent_id=name)[0] for name in ("reporter", "idle"))
    assert dict(reporter.tasks) == {
        "queued": 0,
        "running": 1,
        "completed": 1,
        "failed": 3,
        "cancelled": 0,
    }
    assert (reporter.runs, reporter.completed, reporter.failed, reporter.abandoned) == (4, 1, 2, 1)
    assert reporter.in_progress == 1 and reporter.handed_back == 0
    assert reporter.success_rate == 0.25
    # Abandoned runs have no end of their own, so they are not timed.
    assert reporter.average_seconds == 2.0 and reporter.longest_seconds == 4.0
    assert (reporter.model_calls, reporter.tool_calls, reporter.iterations) == (6, 3, 6)
    assert (reporter.input_tokens, reporter.output_tokens) == (300, 10)
    assert reporter.costs == (("USD", Decimal("0.15")),) and reporter.cost_unknown == 1
    assert reporter.last_run_at == clock.now
    assert idle.runs == 0 and idle.success_rate is None and idle.last_run_at is None
    assert [m.agent_id for m in store.metrics(SCOPE)] == ["idle", "reporter"]
    assert store.metrics(SCOPE, agent_id="nobody") == ()


def test_lists_are_newest_first_filtered_and_bounded(store, clock):
    register(store)
    register(store, agent_id="other")
    ids = []
    for agent in ("reporter", "other", "reporter"):
        ids.append(store.enqueue(SCOPE, agent, "x", actor=ACTOR).id)
        clock.advance(1)
    assert [task.id for task in store.list_tasks(SCOPE)] == ids[::-1]
    assert [task.id for task in store.list_tasks(SCOPE, agent_id="other")] == [ids[1]]
    assert [task.id for task in store.list_tasks(SCOPE, limit=1)] == [ids[2]]
    claim = claim_next(store)
    assert [task.id for task in store.list_tasks(SCOPE, status="running")] == [claim.task.id]
    assert len(store.list_tasks(SCOPE, status="queued", agent_id="reporter")) == 1
    assert [run.task_id for run in store.list_runs(SCOPE, agent_id="reporter")] == [ids[0]]
    assert store.list_runs(SCOPE, agent_id="other") == ()
    assert len(store.list_runs(SCOPE, task_id=ids[0])) == 1
    for bad in (0, 1001):
        with pytest.raises(ValueError, match="limit"):
            store.list_tasks(SCOPE, limit=bad)
        with pytest.raises(ValueError, match="limit"):
            store.list_runs(SCOPE, limit=bad)


def test_rows_that_were_edited_on_disk_are_errors(store, db):
    register(store)
    task = store.enqueue(SCOPE, "reporter", "one", actor=ACTOR)
    claim = claim_next(store)
    store.finish(SCOPE, task.id, claim.lease_token, done(currency="USD", cost=Decimal(1)))
    connection = sqlite3.connect(db)
    connection.execute("UPDATE agent_runs SET cost = 'lots'")
    connection.commit()
    with pytest.raises(StorageError, match="not an amount"):
        store.list_runs(SCOPE)
    connection.execute("UPDATE agent_runs SET cost = '-1'")
    connection.commit()
    with pytest.raises(StorageError, match="not valid"):
        store.metrics(SCOPE)
    connection.execute("UPDATE agent_tasks SET created_at = 'yesterday'")
    connection.commit()
    with pytest.raises(StorageError, match="date and time"):
        store.get_task(SCOPE, task.id)
    connection.execute("UPDATE agent_tasks SET created_at = '2026-11-26T12:00:00', attempts = 0")
    connection.commit()
    connection.close()
    with pytest.raises(StorageError, match="date and time"):
        store.list_tasks(SCOPE)


# ================================================================ the database
def test_the_audit_chain_holds_across_everything_a_task_goes_through(store, db, clock):
    register(store)
    store.enqueue(SCOPE, "reporter", "one", actor=ACTOR, max_attempts=2)
    claim_next(store, lease_seconds=30)
    clock.advance(31)
    store.recover_expired(SCOPE)
    claim = claim_next(store)
    store.finish(SCOPE, claim.task.id, claim.lease_token, done())
    assert audit_types(db) == [
        "agent.created",
        "task.enqueued",
        "task.claimed",
        "task.lease_expired",
        "task.claimed",
        "task.finished",
    ]
    status = SQLiteSecurityStore(db).verify(SCOPE)
    assert status.ok and status.records == 6


def test_a_claim_that_cannot_be_recorded_does_not_happen(store, db):
    """The claim and its audit record are one transaction."""
    register(store)
    task = store.enqueue(SCOPE, "reporter", "one", actor=ACTOR)
    agent = store.get_agent(SCOPE, "reporter")
    assert agent is not None
    connection = sqlite3.connect(db)
    connection.execute("ALTER TABLE audit_log RENAME TO audit_log_gone")
    connection.commit()
    with pytest.raises(StorageError):
        store.claim(SCOPE, task.id, worker="wrk_a", agent_revision=agent.revision)
    connection.execute("ALTER TABLE audit_log_gone RENAME TO audit_log")
    connection.commit()
    connection.close()
    stored = store.get_task(SCOPE, task.id)
    assert stored is not None and stored.status == "queued" and stored.attempts == 0
    assert store.list_runs(SCOPE) == ()


def test_an_older_database_is_migrated_and_keeps_its_data(db):
    sessions = SQLiteSessionStore(db)
    connection = sqlite3.connect(db)
    for table in (
        # Migration 27 (ADR-0031): the recorded tool calls of a task.
        "agent_task_effects",
        "agent_run_events",
        "agent_triggers",
        "agent_schedules",
        "agent_runs",
        "agent_tasks",
        "agents",
        # Slice 4 (migration 10): the keys of pruned tasks.
        "agent_pruned_keys",
        # v0.6 (migration 11, ADR-0021): delegated tasks.
        "agent_delegations",
        # And migration 13 (ADR-0021, section 17): the verdicts of checks.
        "agent_verdicts",
        # And migration 14 (ADR-0021, section 18): the proposals of knowledge.
        "knowledge_proposals",
        # And migration 15 (ADR-0022, slice 1): repositories and assignments.
        "forge_assignments",
        "forge_repos",
        # And migration 16 (ADR-0022, slice 2): the change set of an assignment.
        "forge_changes",
        "forge_write_intents",
        # And migration 17 (ADR-0022, slice 3): the stages of an assignment.
        "forge_stages",
        # And migration 18 (ADR-0022, slice 4): the review of an assignment.
        "forge_reviews",
        # And migration 19 (ADR-0022, slice 5): a linked GitHub repository
        # and the push of a change set.
        "forge_remotes",
        "forge_pushes",
        # And migration 20 (ADR-0022, slice 6): what CI said about a pushed
        # commit, and the fix rounds of an assignment.
        "forge_checks",
        "forge_rounds",
        # And migration 22 (ADR-0024, slice 4): the assistant's memory, its
        # allow list and hand-offs, and the local-only mark.
        "assistant_facts",
        "assistant_summaries",
        "assistant_pieces",
        "assistant_progress",
        "assistant_vectors",
        "assistant_targets",
        "assistant_handoffs",
        "workspace_marks",
        # And migration 24 (ADR-0024, slice 8): the members list and the
        # workspace's rules. (Its column of `agent_tasks` goes with the table.)
        "workspace_members",
        "workspace_rules",
    ):
        connection.execute(f"DROP TABLE {table}")
    # And migration 10's column on the ledger, so that this is a version 6
    # database and not a newer one with a lower number.
    connection.execute("DROP INDEX usage_runs_by_agent")
    connection.execute("ALTER TABLE usage_runs DROP COLUMN agent_id")
    # And migration 12's (ADR-0021, section 15): the second agent of a row.
    connection.execute("DROP INDEX usage_runs_by_also_agent")
    connection.execute("ALTER TABLE usage_runs DROP COLUMN also_agent_id")
    # And migration 18's (ADR-0022, slice 4): the assignment of a row.
    connection.execute("DROP INDEX usage_runs_by_assignment")
    connection.execute("ALTER TABLE usage_runs DROP COLUMN assignment_id")
    # And migration 21's (ADR-0024, section 13.4): the route of a usage line.
    connection.execute("ALTER TABLE usage_models DROP COLUMN route")
    connection.execute("PRAGMA user_version = 6")
    connection.commit()
    connection.close()
    assert has_agent_tables(db) is False
    store = SQLiteAgentStore(db)
    assert has_agent_tables(db) is True
    assert raw(db, "PRAGMA user_version") == [(LATEST_VERSION,)] and LATEST_VERSION >= 7
    register(store)
    assert sessions.list_sessions(SCOPE) == ()


def test_looking_for_the_tables_creates_nothing(db):
    assert has_agent_tables(db) is False
    assert not db.exists() and not db.parent.exists()


# ================================================================ slice 2: keys
def test_a_task_with_a_key_is_queued_once_however_often_it_is_asked_for(store, db, clock):
    register(store)
    first = store.enqueue_once(SCOPE, "reporter", OBJECTIVE, dedupe_key="report:1", actor=ACTOR)
    assert isinstance(first, Enqueued) and first.created is True
    assert first.task.dedupe_key == "report:1" and first.task.status == "queued"
    records = len(audit_types(db))
    clock.advance(60)
    again = store.enqueue_once(
        SCOPE, "reporter", "something else", dedupe_key="report:1", actor=ACTOR, max_attempts=5
    )
    # The task that is there, unchanged, and nothing written about it.
    assert again.created is False and again.task == first.task
    assert len(store.list_tasks(SCOPE)) == 1 and len(audit_types(db)) == records
    # The key is in the record of the one enqueue, the objective is not.
    (record,) = [
        entry
        for entry in SQLiteSecurityStore(db).list_records(SCOPE, limit=50)
        if entry.type == "task.enqueued"
    ]
    assert record.data == {
        "task": first.task.id,
        "agent": "reporter",
        "max_attempts": 1,
        "key": "report:1",
    }
    # Another key is another task. So is no key at all.
    other = store.enqueue_once(SCOPE, "reporter", OBJECTIVE, dedupe_key="report:2", actor=ACTOR)
    assert other.created is True and other.task.id != first.task.id
    assert store.enqueue(SCOPE, "reporter", OBJECTIVE, actor=ACTOR).dedupe_key == ""
    assert store.enqueue(SCOPE, "reporter", OBJECTIVE, actor=ACTOR).dedupe_key == ""
    assert len(store.list_tasks(SCOPE)) == 4


def test_a_key_is_never_free_again_and_belongs_to_one_agent_in_one_workspace(store):
    register(store)
    register(store, "other")
    register(store, scope=OTHER)
    first = store.enqueue_once(SCOPE, "reporter", OBJECTIVE, dedupe_key="k", actor=ACTOR).task
    for finish in ("completed", "cancelled"):
        if finish == "completed":
            claim = claim_next(store)
            store.finish(SCOPE, claim.task.id, claim.lease_token, done())
        again = store.enqueue_once(SCOPE, "reporter", OBJECTIVE, dedupe_key="k", actor=ACTOR)
        # A task that is over still holds its key: the work was asked for
        # once and was done once. `retry` is how that task runs again.
        assert again.created is False and again.task.id == first.id
        assert again.task.status == "completed"
    assert store.enqueue_once(SCOPE, "other", OBJECTIVE, dedupe_key="k", actor=ACTOR).created
    assert store.enqueue_once(OTHER, "reporter", OBJECTIVE, dedupe_key="k", actor=ACTOR).created


@pytest.mark.parametrize("key", ["", " ", "-x", "a b", "a/b", "x" * 65, "k\n", "é"])
def test_a_key_that_is_not_a_key_is_refused(store, key):
    register(store)
    with pytest.raises(StorageError, match="key must be"):
        store.enqueue_once(SCOPE, "reporter", OBJECTIVE, dedupe_key=key, actor=ACTOR)
    assert store.list_tasks(SCOPE) == ()


def test_many_callers_with_one_key_queue_one_task(store, db, clock):
    register(store)
    created: list[bool] = []
    ids: set[str] = set()
    errors: list[BaseException] = []
    start = threading.Barrier(8)

    def caller() -> None:
        try:
            mine = SQLiteAgentStore(db, busy_timeout_seconds=30, clock=clock)
            start.wait(timeout=30)
            queued = mine.enqueue_once(
                SCOPE, "reporter", OBJECTIVE, dedupe_key="nightly:2026-11-26", actor=ACTOR
            )
            created.append(queued.created)
            ids.add(queued.task.id)
        except BaseException as exc:  # reported by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=caller) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert errors == []
    assert sorted(created) == [False] * 7 + [True] and len(ids) == 1
    assert len(store.list_tasks(SCOPE)) == 1
    assert audit_types(db).count("task.enqueued") == 1
    assert SQLiteSecurityStore(db).verify(SCOPE).ok


def test_the_database_itself_refuses_a_second_task_with_one_key(store, db):
    register(store)
    store.enqueue_once(SCOPE, "reporter", OBJECTIVE, dedupe_key="k", actor=ACTOR)
    connection = sqlite3.connect(db)
    try:
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            connection.execute(
                "INSERT INTO agent_tasks (user_id, workspace_id, id, agent_id, objective, "
                "status, queue_seq, attempts, max_attempts, runs, available_at, created_at, "
                "updated_at, dedupe_key) SELECT user_id, workspace_id, 'tsk_forged', agent_id, "
                "objective, status, queue_seq + 1, attempts, max_attempts, runs, available_at, "
                "created_at, updated_at, dedupe_key FROM agent_tasks"
            )
    finally:
        connection.close()
    assert len(store.list_tasks(SCOPE)) == 1


# ================================================================ slice 2: one at a time
def test_an_agent_that_runs_one_task_at_a_time_gets_its_next_task_when_the_first_is_over(
    store, clock
):
    agent = register(store, one_at_a_time=True)
    register(store, "other")
    first = store.enqueue(SCOPE, "reporter", "one", actor=ACTOR)
    second = store.enqueue(SCOPE, "reporter", "two", actor=ACTOR)
    elsewhere = store.enqueue(SCOPE, "other", "three", actor=ACTOR)
    claim = claim_next(store)
    assert claim.task.id == first.id
    # Its second task is not due while the first runs, and can't be claimed
    # even by a worker that goes for it directly.
    due = store.next_due(SCOPE)
    assert due is not None and due.id == elsewhere.id
    assert store.next_due(SCOPE, agent_id="reporter") is None
    assert store.claim(SCOPE, second.id, worker="wrk_b", agent_revision=agent.revision) is None
    waiting = store.get_task(SCOPE, second.id)
    assert waiting is not None and waiting.status == "queued" and waiting.attempts == 0
    # Another agent is not held up by it.
    assert claim_next(store, worker="wrk_b").task.id == elsewhere.id
    store.finish(SCOPE, claim.task.id, claim.lease_token, done())
    assert claim_next(store, worker="wrk_c").task.id == second.id


def test_an_agent_without_the_setting_runs_as_many_tasks_as_there_are_workers(store):
    register(store)
    store.enqueue(SCOPE, "reporter", "one", actor=ACTOR)
    store.enqueue(SCOPE, "reporter", "two", actor=ACTOR)
    assert claim_next(store).task.objective == "one"
    assert claim_next(store, worker="wrk_b").task.objective == "two"


def test_a_dead_workers_task_holds_a_one_at_a_time_agent_only_until_it_is_recovered(store, clock):
    register(store, one_at_a_time=True)
    store.enqueue(SCOPE, "reporter", "one", actor=ACTOR)
    second = store.enqueue(SCOPE, "reporter", "two", actor=ACTOR)
    claim_next(store, lease_seconds=30)
    clock.advance(31)
    assert store.next_due(SCOPE) is None  # still held: nobody has taken it back yet
    (recovered,) = store.recover_expired(SCOPE)
    assert recovered.requeued is False
    assert claim_next(store, worker="wrk_b").task.id == second.id


def test_of_many_workers_only_one_runs_a_task_of_a_one_at_a_time_agent(store, db, clock):
    agent = register(store, one_at_a_time=True)
    tasks = [store.enqueue(SCOPE, "reporter", f"task {n}", actor=ACTOR) for n in range(8)]
    won: list[Claim] = []
    errors: list[BaseException] = []
    start = threading.Barrier(8)

    def worker(number: int) -> None:
        try:
            mine = SQLiteAgentStore(db, busy_timeout_seconds=30, clock=clock)
            start.wait(timeout=30)
            # Each worker goes for a different task: the claim, not the
            # queue's order, is what has to keep them apart.
            claim = mine.claim(
                SCOPE, tasks[number].id, worker=f"wrk_{number}", agent_revision=agent.revision
            )
            if claim is not None:
                won.append(claim)
        except BaseException as exc:  # reported by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(number,)) for number in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert errors == []
    assert len(won) == 1
    assert [task.status for task in store.list_tasks(SCOPE)].count("running") == 1
    assert audit_types(db).count("task.claimed") == 1


# ================================================================ slice 2: backoff
def test_a_task_waits_longer_after_every_attempt_that_failed(store, clock):
    register(store)
    store.enqueue(SCOPE, "reporter", "one", actor=ACTOR, max_attempts=4)
    waits = []
    for _attempt in range(3):
        claim = claim_next(store)
        before = clock.now
        task = store.finish(
            SCOPE, claim.task.id, claim.lease_token, failed(), retry_delay_seconds=300
        ).task
        assert task is not None and task.status == "queued"
        waits.append((task.available_at - before).total_seconds())
        # Not a second before its time.
        clock.now = task.available_at - timedelta(seconds=1)
        assert store.next_due(SCOPE) is None
        clock.now = task.available_at
    assert waits == [300, 600, 1200]
    claim = claim_next(store)
    task = store.finish(SCOPE, claim.task.id, claim.lease_token, failed()).task
    assert task is not None and task.status == "failed" and task.attempts == 4


def test_the_backoff_of_attempts_and_of_hand_backs_are_counted_apart(store, clock):
    register(store)
    store.enqueue(SCOPE, "reporter", "one", actor=ACTOR, max_attempts=3)
    handed = TaskOutcome(state="cancelled", attempted=False, error_code=CANCELLED_CODE)

    def wait_after(outcome: TaskOutcome) -> float:
        claim = claim_next(store)
        before = clock.now
        task = store.finish(
            SCOPE, claim.task.id, claim.lease_token, outcome, retry_delay_seconds=100
        ).task
        assert task is not None and task.status == "queued"
        clock.now = task.available_at
        return (task.available_at - before).total_seconds()

    # First failure, first hand-back, second hand-back, second failure.
    assert wait_after(failed()) == 100
    assert wait_after(handed) == 100
    assert wait_after(handed) == 200
    assert wait_after(failed()) == 200
