"""Parallel children and waiting: several children per run, a deadline for
waiting, cancelling down a tree, and a run counted against two budgets
(ADR-0021, slice 2, section 15).

Every test here has its clock handed to it. Nothing sleeps and nothing reads
the time of day.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest
from pydantic import ValidationError

from vanthor.core.errors import AgentBudgetExceeded, StorageError
from vanthor.memory import Scope, SQLiteSecurityStore
from vanthor.memory.agents import (
    MAX_WAIT_SECONDS,
    MIN_WAIT_SECONDS,
    AgentConfig,
    Claim,
    Finished,
    TaskOutcome,
)
from vanthor.memory.delegation import (
    DELEGATE_TOOL,
    MAX_DELEGATIONS_PER_RUN,
    MAX_DELEGATIONS_PER_TASK,
    MAX_TREE_TASKS,
    Delegated,
)
from vanthor.memory.sqlite import LATEST_VERSION, MIGRATIONS
from vanthor.memory.sqlite_agents import SQLiteAgentStore, config_hash
from vanthor.memory.sqlite_delegation import SQLiteDelegationStore
from vanthor.memory.sqlite_usage import SQLiteUsageStore, read_agent_periods
from vanthor.memory.usage import AgentAllowance, RunUsage

SCOPE = Scope(user_id="local", workspace_id="alpha")
OTHER = Scope(user_id="local", workspace_id="beta")
START = datetime(2026, 11, 26, 12, 7, tzinfo=UTC)
ACTOR = "os:test"
ASKED = "ZQX-delegated-objective-sentinel"
ANSWER = "WVY-child-answer-sentinel"
INTERIM = "PXG-interim-words-sentinel"
WAIT = 600.0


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


def register(agents: SQLiteAgentStore, agent_id: str, scope: Scope = SCOPE, **config):
    return agents.create_agent(
        scope,
        agent_id,
        AgentConfig.model_validate({"tools": ("calculator",), **config}),
        actor=ACTOR,
        confirmation="preapproved",
    )


@pytest.fixture
def agents(db: Path, clock: Clock) -> SQLiteAgentStore:
    """``lead`` may delegate to ``math`` and ``writer`` and waits at most
    ten minutes. ``patient`` may too and waits for ever. ``writer`` may
    delegate to ``math``."""
    store = SQLiteAgentStore(db, clock=clock)
    register(store, "math")
    register(store, "writer", tools=("calculator", DELEGATE_TOOL), delegates=("math",))
    register(
        store,
        "lead",
        tools=("calculator", DELEGATE_TOOL),
        delegates=("math", "writer"),
        wait_at_most_seconds=WAIT,
        max_attempts=2,
    )
    register(store, "patient", tools=("calculator", DELEGATE_TOOL), delegates=("math", "writer"))
    return store


@pytest.fixture
def store(db: Path, clock: Clock, agents: SQLiteAgentStore) -> SQLiteDelegationStore:
    return SQLiteDelegationStore(db, clock=clock)


def claim_task(agents: SQLiteAgentStore, task_id: str, scope: Scope = SCOPE) -> Claim:
    task = agents.get_task(scope, task_id)
    assert task is not None
    agent = agents.get_agent(scope, task.agent_id)
    assert agent is not None
    held = agents.claim(scope, task_id, worker="wrk_test", agent_revision=agent.revision)
    assert held is not None, f"{task_id} could not be claimed"
    return held


def started(agents: SQLiteAgentStore, agent_id: str = "lead", scope: Scope = SCOPE) -> Claim:
    task = agents.enqueue(scope, agent_id, "Do the whole thing", actor=ACTOR)
    return claim_task(agents, task.id, scope)


def ask(store: SQLiteDelegationStore, held: Claim, agent_id: str = "math") -> Delegated:
    return store.delegate(SCOPE, held.task.id, held.lease_token, agent_id=agent_id, objective=ASKED)


def end(agents: SQLiteAgentStore, held: Claim, state: str = "completed", **outcome) -> Finished:
    result = outcome.pop("result", ANSWER if state == "completed" else None)
    return agents.finish(
        SCOPE,
        held.task.id,
        held.lease_token,
        TaskOutcome(state=state, execution_id="exe_1", result=result, **outcome),
    )


def raw(db: Path, sql: str, *params: object) -> list[tuple]:
    connection = sqlite3.connect(db)
    try:
        rows = connection.execute(sql, params).fetchall()
        connection.commit()
        return rows
    finally:
        connection.close()


def records(db: Path, scope: Scope = SCOPE) -> list:
    return list(SQLiteSecurityStore(db).list_records(scope, limit=500))


def status(agents: SQLiteAgentStore, task_id: str) -> str:
    task = agents.get_task(SCOPE, task_id)
    assert task is not None
    return task.status


def revision(agents: SQLiteAgentStore, agent_id: str) -> str:
    agent = agents.get_agent(SCOPE, agent_id)
    assert agent is not None
    return agent.revision


def delegating(agents, store, agent_id: str = "lead", targets=("math", "writer")):
    """A task of ``agent_id`` whose first run delegated to ``targets`` and
    ended. Returns the task's ID and the children's."""
    held = started(agents, agent_id)
    children = [ask(store, held, target) for target in targets]
    assert all(child.accepted for child in children), children
    assert end(agents, held, result=INTERIM).delegated == len(targets)
    return held.task.id, [child.task_id for child in children]


# ================================================================ several children
def test_a_task_waits_for_all_its_children_and_is_shown_them_in_order(db, agents, store):
    assert 1 < MAX_DELEGATIONS_PER_RUN <= MAX_DELEGATIONS_PER_TASK < MAX_TREE_TASKS
    parent, (first, second) = delegating(agents, store, "patient")
    tree = {node.task_id: node for node in store.tree(SCOPE, parent)}
    assert tree[parent].waiting and tree[first].parent_run == tree[second].parent_run == 1
    # One child over is not all of them: the parent is still not due.
    end(agents, claim_task(agents, second), result="second answered")
    assert agents.next_due(SCOPE, agent_id="patient") is None
    assert (
        agents.claim(SCOPE, parent, worker="wrk_x", agent_revision=revision(agents, "patient"))
        is None
    )
    end(agents, claim_task(agents, first), state="failed", error_code="provider_error")
    due = agents.next_due(SCOPE, agent_id="patient")
    assert due is not None and due.id == parent
    shown = store.results_for(SCOPE, parent)
    # In the order they were delegated, whatever order they ended in.
    assert [(r.task_id, r.agent_id, r.status, r.result) for r in shown] == [
        (first, "math", "failed", None),
        (second, "writer", "completed", "second answered"),
    ]
    assert not store.tree(SCOPE, parent)[0].waiting


def test_children_of_one_run_are_counted_in_the_tree_and_the_chain(db, agents, store):
    held = started(agents, "patient")
    for _ in range(MAX_DELEGATIONS_PER_RUN):
        assert ask(store, held).accepted
    assert ask(store, held).reason == "run_limit"
    chain = raw(db, "SELECT COUNT(*) FROM agent_tasks WHERE chain_root = ?", held.task.id)
    assert chain == [(MAX_DELEGATIONS_PER_RUN,)]
    assert len(store.tree(SCOPE, held.task.id)) == 1 + MAX_DELEGATIONS_PER_RUN


# ================================================================ a deadline for waiting
def test_how_long_an_agent_waits_is_bounded_and_stored_as_before_without_one():
    plain = AgentConfig(tools=("calculator",))
    assert plain.wait_at_most_seconds is None
    # An agent without a deadline is written exactly as slice 1 wrote it,
    # so the hash in its audit records still matches.
    assert "wait_at_most_seconds" not in plain.model_dump()
    assert "wait_at_most" not in plain.model_dump_json()
    waiting = AgentConfig(tools=("calculator",), wait_at_most_seconds=WAIT)
    assert waiting.model_dump()["wait_at_most_seconds"] == WAIT
    assert AgentConfig.model_validate_json(waiting.model_dump_json()) == waiting
    assert config_hash(waiting.model_dump_json()) != config_hash(plain.model_dump_json())
    for seconds in (MIN_WAIT_SECONDS, MAX_WAIT_SECONDS):
        assert AgentConfig(wait_at_most_seconds=seconds).wait_at_most_seconds == seconds
    for seconds in (0, -1, MIN_WAIT_SECONDS - 1, MAX_WAIT_SECONDS + 1, float("inf")):
        with pytest.raises(ValidationError):
            AgentConfig(wait_at_most_seconds=seconds)


def test_the_deadline_is_worked_out_by_the_store_and_written_with_the_child(
    db, agents, store, clock
):
    held = started(agents)
    child = ask(store, held)
    origin = store.delegation_of(SCOPE, child.task_id)
    assert origin is not None and origin.wait_until == START + timedelta(seconds=WAIT)
    queued = [r.data for r in records(db) if r.data.get("delegated_by_task") == held.task.id]
    assert [r["wait_until"] for r in queued] == [
        (START + timedelta(seconds=WAIT)).isoformat(timespec="microseconds")
    ]
    # An agent that waits for ever writes no deadline, and its record is as
    # it was in slice 1.
    other = started(agents, "patient")
    forever = store.delegation_of(SCOPE, ask(store, other).task_id)
    assert forever is not None and forever.wait_until is None
    (plain,) = [r.data for r in records(db) if r.data.get("delegated_by_task") == other.task.id]
    assert "wait_until" not in plain


def test_past_the_deadline_the_task_is_due_again_and_is_shown_what_is_not_finished(
    db, agents, store, clock
):
    parent, (slow, quick) = delegating(agents, store)
    end(agents, claim_task(agents, quick), result="quick answered")
    lead = revision(agents, "lead")
    # Just before the deadline: it waits, as a look and as a claim.
    clock.advance(seconds=WAIT - 1)
    assert agents.next_due(SCOPE, agent_id="lead") is None
    assert agents.claim(SCOPE, parent, worker="wrk_x", agent_revision=lead) is None
    assert store.tree(SCOPE, parent)[0].waiting
    # At the deadline: nothing woke it, the question simply returns it.
    clock.advance(seconds=1)
    due = agents.next_due(SCOPE, agent_id="lead")
    assert due is not None and due.id == parent
    assert not store.tree(SCOPE, parent)[0].waiting
    again = claim_task(agents, parent)
    assert again.run == 2
    shown = store.results_for(SCOPE, parent)
    assert [(r.task_id, r.status, r.result) for r in shown] == [
        (slow, "queued", None),
        (quick, "completed", "quick answered"),
    ]
    # The child that was not waited for is still a task like any other.
    assert status(agents, slow) == "queued"


def test_a_task_without_a_deadline_waits_however_long(db, agents, store, clock):
    parent, _children = delegating(agents, store, "patient")
    clock.advance(days=30)
    assert agents.next_due(SCOPE, agent_id="patient") is None
    assert store.tree(SCOPE, parent)[0].waiting


def test_a_deadline_is_not_moved_by_a_change_of_the_agent_a_retry_or_a_cancel(
    db, agents, store, clock
):
    parent, (child, _other) = delegating(agents, store, targets=("math", "math"))
    stored = raw(db, "SELECT task_id, wait_until FROM agent_delegations ORDER BY rowid")
    lead = agents.get_agent(SCOPE, "lead")
    assert lead is not None
    agents.update_agent(
        SCOPE,
        "lead",
        expected_revision=lead.revision,
        config=lead.config.model_copy(update={"wait_at_most_seconds": MAX_WAIT_SECONDS}),
        actor=ACTOR,
        confirmation="preapproved",
    )
    end(agents, claim_task(agents, child), state="failed", error_code="provider_error")
    clock.advance(seconds=WAIT / 2)
    agents.retry_task(SCOPE, child, actor=ACTOR)
    agents.cancel_task(SCOPE, child, actor=ACTOR)
    agents.retry_task(SCOPE, child, actor=ACTOR)
    assert raw(db, "SELECT task_id, wait_until FROM agent_delegations ORDER BY rowid") == stored
    clock.advance(seconds=WAIT / 2)
    due = agents.next_due(SCOPE, agent_id="lead")
    assert due is not None and due.id == parent


def test_a_task_that_completes_without_waiting_takes_its_queued_children_with_it(
    db, agents, store, clock
):
    parent, (queued, running) = delegating(agents, store)
    # `writer` is running and has delegated in its turn: nothing of that is
    # touched while it runs. `math` is queued: nobody will read what it
    # answers.
    writer_run = claim_task(agents, running)
    below_running = ask(store, writer_run).task_id
    clock.advance(seconds=WAIT)
    again = claim_task(agents, parent)
    log = len(records(db))
    done = end(agents, again)
    assert done.task is not None and done.task.status == "completed"
    assert done.abandoned == (queued,) and done.left_running == (running,)
    assert status(agents, queued) == "cancelled"
    assert status(agents, running) == "running" and status(agents, below_running) == "queued"
    new = records(db)[log:]
    (cancelled,) = [r for r in new if r.type == "task.cancelled"]
    assert cancelled.actor == "worker"
    assert cancelled.data == {
        "task": queued,
        "agent": "math",
        "because": "parent_completed",
        "above": parent,
    }
    # In the write that ended the parent: its record is the next one.
    assert [r.type for r in new][:2] == ["task.finished", "task.cancelled"]
    # The run that was not stopped ends. Its task would have gone back to
    # the queue to wait for what it delegated, for a parent that is over:
    # it is cancelled instead, with what it delegated (review of slice 2).
    ended = end(agents, writer_run, result=INTERIM)
    assert (ended.delegated, ended.orphaned) == (1, "parent_completed")
    assert ended.abandoned == (below_running,)
    assert [status(agents, t) for t in (running, below_running)] == ["cancelled", "cancelled"]


def test_what_was_abandoned_is_cancelled_all_the_way_down(db, agents, store, clock):
    parent, (writer_task,) = delegating(agents, store, targets=("writer",))
    writer_run = claim_task(agents, writer_task)
    grandchild = ask(store, writer_run).task_id
    end(agents, writer_run, result=INTERIM)
    # `writer`'s task is queued and waits for `math`'s. Both are below a
    # task that stops waiting.
    clock.advance(seconds=WAIT)
    done = end(agents, claim_task(agents, parent))
    assert done.abandoned == (writer_task, grandchild)
    assert [status(agents, t) for t in (writer_task, grandchild)] == ["cancelled", "cancelled"]
    assert agents.next_due(SCOPE) is None


def test_a_task_that_fails_past_the_deadline_leaves_its_children_as_before(
    db, agents, store, clock
):
    # Decision 12 is the founder's and is as it was: only a task that
    # *completed* takes its queued children with it.
    parent, (child,) = delegating(agents, store, targets=("math",))
    clock.advance(seconds=WAIT)
    first = end(agents, claim_task(agents, parent), state="failed", error_code="provider_error")
    assert first.abandoned == () and first.task is not None and first.task.status == "queued"
    clock.advance(days=1)
    last = end(agents, claim_task(agents, parent), state="failed", error_code="provider_error")
    assert last.abandoned == () and last.task is not None and last.task.status == "failed"
    assert status(agents, child) == "queued"
    assert [r for r in records(db) if r.type == "task.cancelled"] == []


def test_a_task_that_delegates_again_past_the_deadline_waits_for_the_new_child_only(
    db, agents, store, clock
):
    parent, (old,) = delegating(agents, store, targets=("math",))
    clock.advance(seconds=WAIT)
    again = claim_task(agents, parent)
    new = ask(store, again, "writer").task_id
    assert end(agents, again, result=INTERIM).abandoned == ()
    assert status(agents, old) == "queued"
    assert agents.next_due(SCOPE, agent_id="lead") is None
    end(agents, claim_task(agents, new))
    due = agents.next_due(SCOPE, agent_id="lead")
    assert due is not None and due.id == parent
    # Waiting again does not give the task more children than it may have.
    rounds = claim_task(agents, parent)
    for _ in range(MAX_DELEGATIONS_PER_TASK - 2):
        assert ask(store, rounds).accepted
    assert ask(store, rounds).reason == "task_limit"


def test_a_deadline_that_can_not_be_read_fails_no_other_task(db, agents, store):
    parent, (child, other) = delegating(agents, store)
    raw(db, "UPDATE agent_delegations SET wait_until = 'soon' WHERE task_id = ?", child)
    with pytest.raises(StorageError, match="not a stored date and time"):
        store.lineage(SCOPE, child)
    assert store.lineage(SCOPE, other)[0].task_id == other
    shown = {r.task_id: r.status for r in store.results_for(SCOPE, parent)}
    assert shown == {child: "unreadable", other: "queued"}
    assert [n.unreadable for n in store.tree(SCOPE, parent)] == [False, True, False]
    # The queue goes on: the child is still handed out (the worker then
    # fails it as invalid_delegation), and so is the other.
    due = agents.next_due(SCOPE)
    assert due is not None and due.id == child


# ================================================================ cancelling a tree
def test_a_tree_is_cancelled_in_one_write_with_a_record_for_each_task(db, agents, store):
    parent, (math_task, writer_task) = delegating(agents, store, "patient")
    writer_run = claim_task(agents, writer_task)
    grandchild = ask(store, writer_run).task_id
    end(agents, writer_run, result=INTERIM)
    log = len(records(db))
    done = agents.cancel_tree(SCOPE, parent, actor=ACTOR)
    assert done.task.status == "cancelled" and done.running == ()
    assert done.cancelled == (parent, math_task, writer_task, grandchild)
    assert {status(agents, t) for t in done.cancelled} == {"cancelled"}
    new = records(db)[log:]
    assert [(r.type, r.actor, r.data["task"]) for r in new] == [
        ("task.cancelled", ACTOR, task) for task in done.cancelled
    ]
    assert new[0].data == {"task": parent, "agent": "patient", "tree": True}
    assert new[3].data["because"] == "tree_cancelled" and new[3].data["above"] == parent
    assert agents.next_due(SCOPE) is None
    # Again: nothing is queued there any more, and nothing is written.
    again = agents.cancel_tree(SCOPE, parent, actor=ACTOR)
    assert again.cancelled == () and len(records(db)) == log + 4


def test_a_running_task_below_is_not_stopped_and_nothing_below_it_is_touched(db, agents, store):
    parent, (math_task, writer_task) = delegating(agents, store, "patient")
    writer_run = claim_task(agents, writer_task)
    grandchild = ask(store, writer_run).task_id
    log = len(records(db))
    done = agents.cancel_tree(SCOPE, parent, actor=ACTOR)
    assert done.cancelled == (parent, math_task) and done.running == (writer_task,)
    assert status(agents, writer_task) == "running" and status(agents, grandchild) == "queued"
    # It is marked, which is not a cancellation and has no record of its
    # own: the two records are the two tasks that were cancelled. What
    # becomes of it is in tests/unit/test_parallel_review.py.
    assert [r.data["task"] for r in records(db)[log:]] == [parent, math_task]
    assert agents.get_task(SCOPE, writer_task).error_code == "tree_cancelled"


def test_a_running_task_can_not_be_the_one_whose_tree_is_cancelled(db, agents, store):
    held = started(agents, "patient")
    child = ask(store, held).task_id
    log = len(records(db))
    with pytest.raises(StorageError, match="is running"):
        agents.cancel_tree(SCOPE, held.task.id, actor=ACTOR)
    assert status(agents, child) == "queued" and len(records(db)) == log
    with pytest.raises(StorageError, match="no task"):
        agents.cancel_tree(SCOPE, "tsk_nothing", actor=ACTOR)


def test_what_a_failed_task_left_queued_can_be_cancelled_below_it(db, agents, store):
    # Decision 12: a parent that fails leaves its children. A person ends
    # them with the tree's cancel, named by the task that is over.
    held = started(agents, "patient")
    child = ask(store, held).task_id
    end(agents, held, state="failed", error_code="provider_error")
    assert status(agents, held.task.id) == "failed"
    done = agents.cancel_tree(SCOPE, held.task.id, actor=ACTOR)
    assert done.task.status == "failed" and done.cancelled == (child,)


def test_cancelling_a_tree_touches_no_other_tree_and_no_other_workspace(db, agents, store):
    parent, children = delegating(agents, store, "patient")
    _other_parent, other_children = delegating(agents, store, "patient")
    register(agents, "math", OTHER)
    register(agents, "patient", OTHER, tools=(DELEGATE_TOOL,), delegates=("math",))
    there = started(agents, "patient", OTHER)
    answer = store.delegate(
        OTHER, there.task.id, there.lease_token, agent_id="math", objective=ASKED
    )
    assert answer.accepted
    with pytest.raises(StorageError, match="no task"):
        agents.cancel_tree(OTHER, parent, actor=ACTOR)
    agents.cancel_tree(SCOPE, parent, actor=ACTOR)
    assert {status(agents, t) for t in children} == {"cancelled"}
    assert {status(agents, t) for t in other_children} == {"queued"}
    elsewhere = agents.get_task(OTHER, answer.task_id)
    assert elsewhere is not None and elsewhere.status == "queued"


def test_a_cancel_that_fails_in_the_middle_cancels_nothing(db, agents, store):
    parent, children = delegating(agents, store, "patient")
    raw(
        db,
        "CREATE TRIGGER no_second BEFORE UPDATE OF status ON agent_tasks "
        f"WHEN NEW.id = '{children[1]}' BEGIN SELECT RAISE(ABORT, 'refused by the test'); END",
    )
    log = len(records(db))
    with pytest.raises(StorageError, match="refused by the test"):
        agents.cancel_tree(SCOPE, parent, actor=ACTOR)
    assert [status(agents, t) for t in (parent, *children)] == ["queued"] * 3
    assert len(records(db)) == log


def test_cancelling_and_retrying_does_not_start_any_count_again(db, agents, store):
    held = started(agents, "patient")
    for _ in range(MAX_DELEGATIONS_PER_RUN):
        assert ask(store, held).accepted
    end(agents, held, result=INTERIM)
    agents.cancel_tree(SCOPE, held.task.id, actor=ACTOR)
    agents.retry_task(SCOPE, held.task.id, actor=ACTOR)
    again = claim_task(agents, held.task.id)
    assert ask(store, again).accepted
    # Four over all its runs, cancelled or not: the rows are what is counted.
    assert ask(store, again).reason == "task_limit"
    assert len(store.tree(SCOPE, held.task.id)) == 1 + MAX_DELEGATIONS_PER_TASK


def test_a_stored_loop_of_rows_is_walked_once(db, agents, store):
    parent, (child,) = delegating(agents, store, "patient", targets=("math",))
    # A row somebody edited: the first task as a child of its own child.
    raw(
        db,
        "INSERT INTO agent_delegations VALUES ('local', 'alpha', ?, 'patient', ?, 'math', 1, "
        "?, 1, 'patient', '{}', ?, NULL, '', '')",
        parent,
        child,
        parent,
        START.isoformat(),
    )
    done = agents.cancel_tree(SCOPE, parent, actor=ACTOR)
    assert done.cancelled == (parent, child)


# ================================================================ a database from before
def test_a_look_at_a_version_11_database_reads_it_as_it_is_and_changes_nothing(
    db, monkeypatch, clock
):
    with monkeypatch.context() as patch:
        patch.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:11])
        patch.setattr("vanthor.memory.sqlite.LATEST_VERSION", 11)
        patch.setattr("vanthor.memory.sqlite_agents.LATEST_VERSION", 11)
        old = SQLiteAgentStore(db, clock=clock)
        register(old, "math")
        register(old, "lead", tools=(DELEGATE_TOOL,), delegates=("math",))
        parent = old.enqueue(SCOPE, "lead", "Do the whole thing", actor=ACTOR)
        child = old.enqueue(SCOPE, "math", ASKED, actor=ACTOR)
    assert raw(db, "PRAGMA user_version") == [(11,)]
    # The rows of slice 1, written as slice 1 wrote them.
    raw(
        db,
        "INSERT INTO agent_delegations (user_id, workspace_id, task_id, agent_id, "
        "parent_task_id, parent_agent_id, parent_run, root_task_id, depth, payer_agent_id, "
        "authority, created_at) VALUES ('local', 'alpha', ?, 'math', ?, 'lead', 1, ?, 1, "
        "'lead', ?, ?)",
        child.id,
        parent.id,
        parent.id,
        '{"tools":["calculator"],"max_iterations":8,"max_tool_calls":16,"timeout_seconds":60.0}',
        START.isoformat(),
    )
    raw(
        db,
        "INSERT INTO usage_runs (user_id, workspace_id, execution_id, started_at, day, month, "
        "expires_at, status, state, currency, reserved, cost, known_cost, charged, "
        "model_calls, input_tokens, output_tokens, finished_at, agent_id) VALUES ('local', "
        "'alpha', 'exe_old', ?, '2026-11-26', '2026-11', ?, 'open', '', 'USD', '0.25', NULL, "
        "'0', '0', 0, 0, 0, NULL, 'lead')",
        START.isoformat(),
        (START + timedelta(hours=1)).isoformat(),
    )
    schema = raw(db, "SELECT type, name, sql FROM sqlite_master ORDER BY name")
    looking = SQLiteAgentStore(db, clock=clock, read_only=True)
    reader = SQLiteDelegationStore(db, clock=clock, read_only=True)
    allowance = AgentAllowance(agent_id="lead", day=D("1.00"))
    seen = {
        "due": looking.next_due(SCOPE),
        "due_lead": looking.next_due(SCOPE, agent_id="lead"),
        "origin": reader.delegation_of(SCOPE, child.id),
        "lineage": reader.lineage(SCOPE, child.id),
        "results": reader.results_for(SCOPE, parent.id),
        "tree": reader.tree(SCOPE, child.id),
        "budget": read_agent_periods(db, SCOPE, allowance, currency="USD", now=START),
    }
    # The task that waits is not due and its child is, there is no deadline,
    # and the ledger's row counts against the one agent it names.
    assert seen["due"] is not None and seen["due"].id == child.id
    assert seen["due_lead"] is None
    assert seen["origin"] is not None and seen["origin"].wait_until is None
    assert seen["origin"].ceiling().tools == ("calculator",)
    assert [r.status for r in seen["results"]] == ["queued"]
    assert [(n.task_id, n.waiting, n.wait_until) for n in seen["tree"]] == [
        (parent.id, True, None),
        (child.id, False, None),
    ]
    assert [p.reserved for p in seen["budget"]] == [D("0.25")]
    with pytest.raises(StorageError, match="opened for reading only"):
        looking.cancel_tree(SCOPE, parent.id, actor=ACTOR)
    assert raw(db, "PRAGMA user_version") == [(11,)]
    assert raw(db, "SELECT type, name, sql FROM sqlite_master ORDER BY name") == schema
    # The first command that changes something brings it up to date, and
    # every look gives the rows it gave before.
    migrated = SQLiteAgentStore(db, clock=clock)
    after = SQLiteDelegationStore(db, clock=clock)
    assert raw(db, "PRAGMA user_version") == [(LATEST_VERSION,)] and LATEST_VERSION == 23
    assert {
        "due": migrated.next_due(SCOPE),
        "due_lead": migrated.next_due(SCOPE, agent_id="lead"),
        "origin": after.delegation_of(SCOPE, child.id),
        "lineage": after.lineage(SCOPE, child.id),
        "results": after.results_for(SCOPE, parent.id),
        "tree": after.tree(SCOPE, child.id),
        "budget": read_agent_periods(db, SCOPE, allowance, currency="USD", now=START),
    } == seen
    assert raw(db, "SELECT wait_until FROM agent_delegations") == [(None,)]
    assert raw(db, "SELECT also_agent_id FROM usage_runs") == [("",)]


# ================================================================ two budgets
LEAD = AgentAllowance(agent_id="lead", day=D("1.00"))
MATH = AgentAllowance(agent_id="math", day=D("0.30"))


@pytest.fixture
def ledger(db: Path, clock: Clock) -> SQLiteUsageStore:
    return SQLiteUsageStore(db, clock=clock)


def reserve(store: SQLiteUsageStore, run: str, max_cost: str | None = None):
    return store.reserve(
        SCOPE,
        execution_id=run,
        currency="USD",
        max_cost=None if max_cost is None else D(max_cost),
        timeout_seconds=60,
    )


def spend(store: SQLiteUsageStore, run: str, cost: str) -> None:
    reserve(store, run, cost)
    store.settle(
        SCOPE,
        run,
        RunUsage(state="completed", currency="USD", cost=D(cost), known_cost=D(cost)),
    )


def left(store: SQLiteUsageStore, allowance: AgentAllowance) -> D:
    (day,) = store.agent_periods(SCOPE, allowance, currency="USD")
    return day.available


def test_a_delegated_run_is_one_row_counted_against_both_agents(db, ledger):
    both = ledger.for_agent(LEAD, also=MATH)
    spend(both, "r1", "0.10")
    assert raw(db, "SELECT agent_id, also_agent_id FROM usage_runs") == [("lead", "math")]
    assert (left(ledger, LEAD), left(ledger, MATH)) == (D("0.90"), D("0.20"))
    # The agent's own runs and the runs it did for another are one sum.
    spend(ledger.for_agent(MATH), "r2", "0.05")
    assert (left(ledger, LEAD), left(ledger, MATH)) == (D("0.90"), D("0.15"))
    # And the workspace's ledger has each run once.
    assert raw(db, "SELECT COUNT(*) FROM usage_runs") == [(2,)]


def test_a_run_gets_the_smallest_of_what_both_agents_leave(db, ledger):
    both = ledger.for_agent(LEAD, also=MATH)
    assert reserve(both, "r1", "0.05").cap == D("0.05")
    # What is reserved is held against both until the run is settled.
    assert (left(ledger, LEAD), left(ledger, MATH)) == (D("0.95"), D("0.25"))
    # With no limit of its own, a run gets what the tighter budget has left.
    assert reserve(both, "r2").cap == D("0.25")
    assert (left(ledger, LEAD), left(ledger, MATH)) == (D("0.70"), D("0.00"))


def test_a_run_needs_room_in_both_budgets_and_a_refusal_writes_nothing(db, ledger):
    spend(ledger.for_agent(MATH), "r1", "0.30")
    with pytest.raises(AgentBudgetExceeded, match="agent math"):
        reserve(ledger.for_agent(LEAD, also=MATH), "r2", "0.10")
    spend(ledger.for_agent(LEAD), "r3", "1.00")
    roomy = AgentAllowance(agent_id="writer", day=D("5.00"))
    with pytest.raises(AgentBudgetExceeded, match="agent lead"):
        reserve(ledger.for_agent(LEAD, also=roomy), "r4", "0.10")
    assert [row[0] for row in raw(db, "SELECT execution_id FROM usage_runs")] == ["r1", "r3"]


def test_a_second_agent_without_a_budget_is_named_all_the_same(db, ledger):
    unlimited = AgentAllowance(agent_id="math")
    spend(ledger.for_agent(LEAD, also=unlimited), "r1", "0.10")
    assert raw(db, "SELECT agent_id, also_agent_id FROM usage_runs") == [("lead", "math")]
    # A budget it is given later counts what it already ran this month.
    assert left(ledger, MATH) == D("0.20")


def test_no_row_names_one_agent_twice(db, ledger):
    spend(ledger.for_agent(LEAD, also=LEAD), "r1", "0.10")
    assert raw(db, "SELECT agent_id, also_agent_id FROM usage_runs") == [("lead", "")]
    assert left(ledger, LEAD) == D("0.90")


def test_a_look_at_a_budget_counts_the_runs_done_for_others(db, ledger, clock):
    spend(ledger.for_agent(LEAD, also=MATH), "r1", "0.10")
    seen = read_agent_periods(db, SCOPE, MATH, currency="USD", now=clock.now)
    assert seen == ledger.agent_periods(SCOPE, MATH, currency="USD")
    assert [p.spent for p in seen] == [D("0.10")]
