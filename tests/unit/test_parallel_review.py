"""What the independent review of slice 2 found (ADR-0021, "Review fixes
(slice 2)"), each finding as a test:

* M1: a task that was running when nobody waited for it any more is not
  queued again for nobody.
* M2: past its deadline a task does not go ahead of the tasks it delegated
  that are queued and could be started.
* M3: a task that completes cancels only what it stopped waiting for, and
  nothing at all for an agent without a deadline.
* L1, L2, L5: whose budget refused, the index on the second agent, and the
  cases the first tests left out.

Every test has its clock handed to it. Nothing sleeps, nothing reads the
time of day, and no process is started.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

from vanthor.core.errors import AgentBudgetExceeded, BudgetExceeded
from vanthor.memory import Scope, SQLiteSecurityStore
from vanthor.memory.agents import (
    ORPHAN_REASONS,
    PARENT_COMPLETED,
    TREE_CANCELLED,
    AgentConfig,
    Claim,
    Finished,
    TaskOutcome,
)
from vanthor.memory.delegation import DELEGATE_TOOL
from vanthor.memory.sqlite_agents import SQLiteAgentStore
from vanthor.memory.sqlite_delegation import SQLiteDelegationStore
from vanthor.memory.sqlite_usage import (
    _SQL_AGENT_RUNS_OF_MONTH,
    SQLiteUsageStore,
)
from vanthor.memory.usage import AgentAllowance

SCOPE = Scope(user_id="local", workspace_id="alpha")
START = datetime(2026, 11, 26, 12, 7, tzinfo=UTC)
ACTOR = "os:test"
WAIT = 600.0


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


def register(agents: SQLiteAgentStore, agent_id: str, **config) -> None:
    agents.create_agent(
        SCOPE,
        agent_id,
        AgentConfig.model_validate({"tools": ("calculator",), **config}),
        actor=ACTOR,
        confirmation="preapproved",
    )


@pytest.fixture
def agents(db: Path, clock: Clock) -> SQLiteAgentStore:
    """``lead`` hands work to ``math``, ``writer`` and ``once`` and waits at
    most ten minutes. ``patient`` does too and waits for ever. ``writer``
    and ``once`` may hand work to ``math``. ``once`` has one attempt, the
    others that run delegated work have three."""
    store = SQLiteAgentStore(db, clock=clock)
    delegating = {"tools": ("calculator", DELEGATE_TOOL), "delegates": ("math",)}
    register(store, "math", max_attempts=3)
    register(store, "writer", max_attempts=3, **delegating)
    register(store, "once", **delegating)
    leading = {
        "tools": ("calculator", DELEGATE_TOOL),
        "delegates": ("math", "writer", "once"),
        "max_attempts": 2,
    }
    register(store, "lead", wait_at_most_seconds=WAIT, **leading)
    register(store, "patient", **leading)
    return store


@pytest.fixture
def store(db: Path, clock: Clock, agents: SQLiteAgentStore) -> SQLiteDelegationStore:
    return SQLiteDelegationStore(db, clock=clock)


def claim_task(agents: SQLiteAgentStore, task_id: str) -> Claim:
    task = agents.get_task(SCOPE, task_id)
    assert task is not None
    agent = agents.get_agent(SCOPE, task.agent_id)
    assert agent is not None
    held = agents.claim(SCOPE, task_id, worker="wrk_test", agent_revision=agent.revision)
    assert held is not None, f"{task_id} could not be claimed"
    return held


def ask(store: SQLiteDelegationStore, held: Claim, agent_id: str = "math") -> str:
    made = store.delegate(
        SCOPE, held.task.id, held.lease_token, agent_id=agent_id, objective="a part"
    )
    assert made.accepted, made
    return str(made.task_id)


def end(agents: SQLiteAgentStore, held: Claim, state: str = "completed", **outcome) -> Finished:
    return agents.finish(
        SCOPE,
        held.task.id,
        held.lease_token,
        TaskOutcome(
            state=state,
            execution_id="exe_1",
            result="an answer" if state == "completed" else None,
            **outcome,
        ),
        retry_delay_seconds=0,
    )


def fail(agents: SQLiteAgentStore, held: Claim) -> Finished:
    return end(agents, held, state="failed", error_code="provider_error", error_message="down")


def delegating(agents, store, agent_id: str = "lead", targets=("math",)):
    """A task of ``agent_id`` whose first run delegated to ``targets`` and
    ended. Returns the task's ID and the children's."""
    task = agents.enqueue(SCOPE, agent_id, "Do the whole thing", actor=ACTOR)
    held = claim_task(agents, task.id)
    children = [ask(store, held, target) for target in targets]
    assert end(agents, held).delegated == len(targets)
    return task.id, children


def raw(db: Path, sql: str, *params: object) -> list[tuple]:
    connection = sqlite3.connect(db)
    try:
        rows = connection.execute(sql, params).fetchall()
        connection.commit()
        return rows
    finally:
        connection.close()


def records(db: Path) -> list:
    return list(SQLiteSecurityStore(db).list_records(SCOPE, limit=500))


def task_of(agents: SQLiteAgentStore, task_id: str):
    task = agents.get_task(SCOPE, task_id)
    assert task is not None
    return task


def status(agents: SQLiteAgentStore, task_id: str) -> str:
    return task_of(agents, task_id).status


def due(agents: SQLiteAgentStore, **look) -> str | None:
    found = agents.next_due(SCOPE, **look)
    return None if found is None else found.id


# ================================================================ M1: not queued again for nobody
def running_past_the_deadline(agents, store, clock, target: str = "writer"):
    """A parent that completed past its deadline while its one child was
    running. Returns the parent, the child and the child's claim."""
    parent, (child,) = delegating(agents, store, targets=(target,))
    child_run = claim_task(agents, child)
    clock.advance(seconds=WAIT + 1)
    assert due(agents) == parent
    done = end(agents, claim_task(agents, parent))
    assert done.task is not None and done.task.status == "completed"
    # The child runs on: it is reported, not cancelled.
    assert done.abandoned == () and done.left_running == (child,)
    assert status(agents, child) == "running"
    return parent, child, child_run


def test_a_child_that_was_running_when_its_parent_completed_is_not_queued_again(
    db, agents, store, clock
):
    parent, child, child_run = running_past_the_deadline(agents, store, clock)
    log = len(records(db))
    # Its run fails with two attempts left. It would have been queued again,
    # and run again, for a task that is over.
    ended = fail(agents, child_run)
    assert ended.accepted and ended.orphaned == PARENT_COMPLETED
    assert ended.task is not None and ended.task.status == "cancelled"
    assert (ended.task.attempts, ended.task.max_attempts) == (1, 3)
    assert ended.task.error_code == PARENT_COMPLETED and ended.task.finished_at == clock.now
    assert ended.fired == () and ended.trigger_notices == ()
    assert due(agents) is None
    # In the same write: how the run ended, and why the task was cancelled.
    finished, cancelled = records(db)[log:]
    assert finished.type == "task.finished" and finished.data["state"] == "failed"
    assert (finished.data["status"], finished.data["because"]) == ("cancelled", PARENT_COMPLETED)
    assert (cancelled.type, cancelled.actor) == ("task.cancelled", "worker")
    assert cancelled.data == {
        "task": child,
        "agent": "writer",
        "because": PARENT_COMPLETED,
        "above": parent,
        "run": 1,
    }
    # The run itself is in the history as what it was.
    (run,) = agents.list_runs(SCOPE, task_id=child)
    assert (run.outcome, run.error_code) == ("failed", "provider_error")


def test_an_orphan_that_delegated_is_cancelled_with_what_it_delegated(db, agents, store, clock):
    _parent, child, child_run = running_past_the_deadline(agents, store, clock)
    grandchild = ask(store, child_run)
    ended = end(agents, child_run)
    # The run completed and delegated: before, the task went back to the
    # queue to wait for a grandchild whose answer nobody would ever read.
    assert (ended.delegated, ended.orphaned) == (1, PARENT_COMPLETED)
    assert ended.abandoned == (grandchild,)
    assert [status(agents, t) for t in (child, grandchild)] == ["cancelled", "cancelled"]
    assert task_of(agents, child).result is None
    assert due(agents) is None
    reasons = [r.data["because"] for r in records(db) if r.type == "task.cancelled"]
    assert reasons == [PARENT_COMPLETED, PARENT_COMPLETED]


def test_a_child_whose_run_answers_is_completed_like_any_other(db, agents, store, clock):
    _parent, _child, child_run = running_past_the_deadline(agents, store, clock, target="math")
    ended = end(agents, child_run)
    # Nothing is thrown away that was already done: only *another* run is
    # what nobody needs.
    assert ended.orphaned == "" and ended.task is not None
    assert (ended.task.status, ended.task.result, ended.task.error_code) == (
        "completed",
        "an answer",
        "",
    )


def test_a_child_taken_back_from_a_dead_worker_is_not_queued_again_either(db, agents, store, clock):
    parent, child, _child_run = running_past_the_deadline(agents, store, clock)
    clock.advance(days=1)
    (lost,) = agents.recover_expired(SCOPE)
    assert lost.task.id == child and not lost.requeued
    assert (lost.task.status, lost.orphaned) == ("cancelled", PARENT_COMPLETED)
    assert lost.task.error_code == PARENT_COMPLETED and lost.fired == ()
    expired, cancelled = records(db)[-2:]
    assert expired.type == "task.lease_expired"
    assert (expired.data["status"], expired.data["because"]) == ("cancelled", PARENT_COMPLETED)
    assert cancelled.type == "task.cancelled" and cancelled.data["above"] == parent
    (run,) = agents.list_runs(SCOPE, task_id=child)
    assert (run.outcome, run.error_code) == ("abandoned", "lease_expired")
    assert due(agents) is None and agents.recover_expired(SCOPE) == ()


def test_a_tree_that_is_cancelled_marks_what_is_running_below(db, agents, store):
    parent, (math_task, writer_task) = delegating(
        agents, store, "patient", targets=("math", "writer")
    )
    writer_run = claim_task(agents, writer_task)
    grandchild = ask(store, writer_run)
    done = agents.cancel_tree(SCOPE, parent, actor=ACTOR)
    assert done.cancelled == (parent, math_task) and done.running == (writer_task,)
    # Not stopped, and nothing below it is touched while it runs.
    assert status(agents, writer_task) == "running" and status(agents, grandchild) == "queued"
    assert task_of(agents, writer_task).error_code == TREE_CANCELLED
    # Its run delegated and ended: it is not queued again, and what it
    # delegated goes with it, as the person asked.
    ended = end(agents, writer_run)
    assert ended.orphaned == TREE_CANCELLED and ended.abandoned == (grandchild,)
    assert [status(agents, t) for t in (writer_task, grandchild)] == ["cancelled", "cancelled"]
    last = [r for r in records(db) if r.type == "task.cancelled"][-2:]
    assert [(r.actor, r.data["task"], r.data["because"]) for r in last] == [
        ("worker", writer_task, TREE_CANCELLED),
        ("worker", grandchild, TREE_CANCELLED),
    ]
    assert due(agents) is None


def test_a_marked_task_that_fails_for_good_leaves_nothing_queued_below_it(db, agents, store):
    parent, (once_task,) = delegating(agents, store, "patient", targets=("once",))
    once_run = claim_task(agents, once_task)
    grandchild = ask(store, once_run)
    assert agents.cancel_tree(SCOPE, parent, actor=ACTOR).running == (once_task,)
    ended = fail(agents, once_run)
    # It had one attempt: it failed, as it would have. The person cancelled
    # the tree, so what is queued below it is cancelled now.
    assert ended.orphaned == "" and ended.task is not None and ended.task.status == "failed"
    assert ended.task.error_code == "provider_error"
    assert ended.abandoned == (grandchild,) and status(agents, grandchild) == "cancelled"


def test_a_mark_is_about_one_run_and_a_person_can_put_the_task_back(db, agents, store):
    parent, (writer_task,) = delegating(agents, store, "patient", targets=("writer",))
    writer_run = claim_task(agents, writer_task)
    agents.cancel_tree(SCOPE, parent, actor=ACTOR)
    assert fail(agents, writer_run).orphaned == TREE_CANCELLED
    # A person retries it. That is a new ask: the run is like any other,
    # and is queued again when it fails with attempts left.
    agents.retry_task(SCOPE, writer_task, actor=ACTOR)
    again = claim_task(agents, writer_task)
    assert again.task.error_code not in ORPHAN_REASONS
    ended = fail(agents, again)
    assert ended.orphaned == "" and ended.task is not None and ended.task.status == "queued"


def test_without_a_deadline_a_retried_child_is_queued_again_as_it_always_was(db, agents, store):
    # Slice 1's behaviour, kept: `patient` has no deadline, so nothing of
    # slice 2 decides anything about what it delegated.
    parent, (child,) = delegating(agents, store, "patient", targets=("writer",))
    end(agents, claim_task(agents, child))
    assert end(agents, claim_task(agents, parent)).task.status == "completed"  # type: ignore[union-attr]
    raw(db, "UPDATE agent_tasks SET status = 'failed' WHERE id = ?", child)
    agents.retry_task(SCOPE, child, actor=ACTOR)
    ended = fail(agents, claim_task(agents, child))
    assert ended.orphaned == "" and ended.task is not None and ended.task.status == "queued"
    assert [r for r in records(db) if r.type == "task.cancelled"] == []


def test_a_child_queued_again_during_its_parents_last_run_gets_one_run_and_no_more(
    db, agents, store, clock
):
    """The gap that is left, and its bound. A child that a worker queues
    again while its parent's last run is going on can't be told from one a
    person put back (both were written after the parent's claim), so the
    parent's completion spares it. It is run once more, and that run is
    its last: it is not queued again under a completed parent."""
    parent, (child,) = delegating(agents, store, targets=("writer",))
    child_run = claim_task(agents, child)
    clock.advance(seconds=WAIT + 1)
    parent_run = claim_task(agents, parent)
    clock.advance(seconds=1)
    assert fail(agents, child_run).task.status == "queued"  # type: ignore[union-attr]
    clock.advance(seconds=1)
    done = end(agents, parent_run)
    assert done.abandoned == () and done.left_running == ()
    assert due(agents) == child
    ended = fail(agents, claim_task(agents, child))
    assert ended.orphaned == PARENT_COMPLETED and status(agents, child) == "cancelled"
    assert due(agents) is None


# ================================================================ M2: the parent does not overtake
def test_past_the_deadline_queued_children_are_started_before_their_parent(
    db, agents, store, clock
):
    parent, kids = delegating(agents, store, targets=("math", "writer", "math"))
    # The parent was queued first, so it is ahead of all of them.
    order = [row[0] for row in raw(db, "SELECT id FROM agent_tasks ORDER BY queue_seq")]
    assert order == [parent, *kids]
    # One worker. The first child takes longer than the parent waits.
    first = claim_task(agents, str(due(agents)))
    assert first.task.id == kids[0]
    clock.advance(seconds=WAIT + 1)
    end(agents, first)
    # The deadline has passed and the parent could be claimed. The look
    # hands out the children that were never started, in their order.
    for kid in kids[1:]:
        assert due(agents) == kid
        end(agents, claim_task(agents, kid))
    assert due(agents) == parent
    done = end(agents, claim_task(agents, parent))
    assert done.abandoned == () and done.left_running == ()
    assert [status(agents, k) for k in kids] == ["completed"] * 3
    assert [r for r in records(db) if r.type == "task.cancelled"] == []


def test_a_child_this_look_can_not_start_does_not_hold_its_parent(db, agents, store, clock):
    parent, (math_task, writer_task) = delegating(agents, store, targets=("math", "writer"))
    clock.advance(seconds=WAIT + 1)
    assert due(agents) == math_task
    # A look that serves only `lead` starts nothing of `math`.
    assert due(agents, agent_id="lead") == parent
    # Neither does one that passed these tasks, or their agents, over.
    assert due(agents, skip_tasks={math_task, writer_task}) == parent
    assert due(agents, skip_agents={"math", "writer"}) == parent
    assert due(agents, skip_agents={"math"}) == writer_task
    # A switched-off agent's task is not due, and one that waits for its
    # next attempt is not due yet.
    writer = agents.get_agent(SCOPE, "writer")
    assert writer is not None
    agents.update_agent(
        SCOPE,
        "writer",
        expected_revision=writer.revision,
        actor=ACTOR,
        status="disabled",
        confirmation="preapproved",
    )
    later = (clock.now + timedelta(hours=1)).isoformat()
    raw(db, "UPDATE agent_tasks SET available_at = ? WHERE id = ?", later, math_task)
    assert due(agents) == parent
    # That is the case a deadline is for: the parent answers without them.
    done = end(agents, claim_task(agents, parent))
    assert done.abandoned == (math_task, writer_task)


def test_a_running_child_does_not_hold_its_parent_past_the_deadline(db, agents, store, clock):
    parent, (child,) = delegating(agents, store)
    claim_task(agents, child)
    assert due(agents) is None
    clock.advance(seconds=WAIT + 1)
    assert due(agents) == parent


def test_work_two_levels_down_is_started_before_the_task_at_the_top(db, agents, store, clock):
    parent, (writer_task,) = delegating(agents, store, targets=("writer",))
    writer_run = claim_task(agents, writer_task)
    grandchild = ask(store, writer_run)
    end(agents, writer_run)
    clock.advance(seconds=WAIT + 1)
    # `writer`'s task waits for `math`'s, and can't be started. `math`'s
    # can: it goes first, then the task that waited for it, then the top.
    assert due(agents) == grandchild
    end(agents, claim_task(agents, grandchild))
    assert due(agents) == writer_task
    end(agents, claim_task(agents, writer_task))
    assert due(agents) == parent


def test_the_order_never_makes_a_queue_stand_still(db, agents, store, clock):
    parent, (child,) = delegating(agents, store)
    # A row somebody edited: the first task as a child of its own child,
    # so each of the two has the other queued below it.
    raw(
        db,
        "INSERT INTO agent_delegations VALUES ('local', 'alpha', ?, 'lead', ?, 'math', 1, "
        "?, 1, 'lead', '{}', ?, ?, '', '')",
        parent,
        child,
        parent,
        START.isoformat(),
        START.isoformat(),
    )
    clock.advance(seconds=WAIT + 1)
    assert due(agents) == parent
    # And the claim does not ask about the order at all: it is a courtesy
    # of the look, not a bound.
    assert claim_task(agents, parent).task.id == parent


# ================================================================ M3: only what it stopped waiting for
def test_without_a_deadline_a_completion_cancels_nothing_below_a_failed_child(db, agents, store):
    # Decision 12, as in slice 1: what a failed task left queued is left.
    parent, (child,) = delegating(agents, store, "patient", targets=("once",))
    child_run = claim_task(agents, child)
    grandchild = ask(store, child_run)
    assert fail(agents, child_run).task.status == "failed"  # type: ignore[union-attr]
    assert raw(db, "SELECT wait_until FROM agent_delegations") == [(None,), (None,)]
    done = end(agents, claim_task(agents, parent))
    assert done.task is not None and done.task.status == "completed"
    assert done.abandoned == () and status(agents, grandchild) == "queued"
    assert [r for r in records(db) if r.type == "task.cancelled"] == []
    # Slice 1 ran it, and so does this.
    assert due(agents) == grandchild


def test_with_a_deadline_the_walk_still_does_not_go_through_a_failed_child(
    db, agents, store, clock
):
    parent, (child,) = delegating(agents, store, targets=("once",))
    child_run = claim_task(agents, child)
    grandchild = ask(store, child_run)
    fail(agents, child_run)
    clock.advance(seconds=WAIT + 1)
    done = end(agents, claim_task(agents, parent))
    assert done.abandoned == () and status(agents, grandchild) == "queued"


@pytest.mark.parametrize("agent_id", ["patient", "lead"])
def test_a_child_a_person_retried_while_the_parent_ran_is_not_cancelled(
    db, agents, store, clock, agent_id
):
    parent, (child,) = delegating(agents, store, agent_id, targets=("once",))
    fail(agents, claim_task(agents, child))
    clock.advance(seconds=WAIT + 1)
    parent_run = claim_task(agents, parent)  # shown the failure
    agents.retry_task(SCOPE, child, actor=ACTOR)  # at the same instant, even
    done = end(agents, parent_run)
    assert done.task is not None and done.task.status == "completed"
    assert done.abandoned == () and status(agents, child) == "queued"
    assert [r for r in records(db) if r.type == "task.cancelled"] == []


def test_a_child_whose_own_deadline_has_not_passed_is_not_cancelled(db, agents, store, clock):
    # Two runs delegated, ten minutes apart. The second child is retried by
    # hand so that the parent can be claimed while that child's deadline is
    # still ahead: only the first child was given up on.
    parent, (old,) = delegating(agents, store)
    clock.advance(seconds=WAIT + 1)
    again = claim_task(agents, parent)
    new = ask(store, again, "once")
    end(agents, again)
    fail(agents, claim_task(agents, new))
    clock.advance(seconds=5)
    agents.retry_task(SCOPE, new, actor=ACTOR)
    raw(db, "UPDATE agent_tasks SET status = 'failed' WHERE id = ?", new)
    clock.advance(seconds=5)
    last = claim_task(agents, parent)
    raw(db, "UPDATE agent_tasks SET status = 'queued' WHERE id = ?", new)
    done = end(agents, last)
    # `new` was written before the parent's claim and is queued, and it is
    # spared for one reason only: its deadline has not passed.
    assert task_of(agents, new).updated_at < last.task.started_at  # type: ignore[operator]
    assert done.abandoned == (old,) and status(agents, new) == "queued"


# ================================================================ L1: whose budget refused
LEAD = AgentAllowance(agent_id="lead", day=D("1.00"))
MATH = AgentAllowance(agent_id="math", day=D("0.30"))


def reserve(ledger, run: str, cost: str = "0.10"):
    return ledger.reserve(
        SCOPE, execution_id=run, currency="USD", max_cost=D(cost), timeout_seconds=60
    )


def test_a_refusal_says_whose_budget_it_was(db, clock):
    ledger = SQLiteUsageStore(db, clock=clock)
    both = ledger.for_agent(LEAD, also=MATH)
    reserve(ledger.for_agent(MATH), "r1", "0.30")
    with pytest.raises(AgentBudgetExceeded) as refused:
        reserve(both, "r2")
    assert refused.value.agent_id == "math" and refused.value.code == "agent_budget"
    reserve(ledger.for_agent(LEAD), "r3", "1.00")
    with pytest.raises(AgentBudgetExceeded) as refused:
        reserve(ledger.for_agent(LEAD, also=AgentAllowance(agent_id="writer", day=D("5"))), "r4")
    assert refused.value.agent_id == "lead"
    # A budget of 0 that admits only free runs names its agent too.
    with pytest.raises(AgentBudgetExceeded) as refused:
        reserve(ledger.for_agent(AgentAllowance(agent_id="once", day=D("0"))), "r5")
    assert refused.value.agent_id == "once"
    # Still the kind of error everything that refuses a run looks for.
    assert isinstance(refused.value, BudgetExceeded)
    assert AgentBudgetExceeded("no room").agent_id == ""


# ================================================================ L2: the index is used
def test_the_runs_done_for_others_are_found_through_their_index(db, clock):
    SQLiteUsageStore(db, clock=clock)
    connection = sqlite3.connect(db)
    try:
        plan = " | ".join(
            str(row[3])
            for row in connection.execute(
                "EXPLAIN QUERY PLAN " + _SQL_AGENT_RUNS_OF_MONTH,
                ("local", "alpha", "math", "2026-11", "local", "alpha", "math", "2026-11"),
            )
        )
    finally:
        connection.close()
    # The partial index of migration 12 serves the half that reads the
    # second name, and no half reads the whole table.
    assert "usage_runs_by_also_agent" in plan, plan
    assert "SCAN usage_runs" not in plan, plan


def test_both_halves_of_the_statement_count_each_run_once(db, clock):
    ledger = SQLiteUsageStore(db, clock=clock)
    reserve(ledger.for_agent(LEAD, also=MATH), "r1", "0.05")
    reserve(ledger.for_agent(MATH), "r2", "0.05")
    reserve(ledger.for_agent(MATH, also=MATH), "r3", "0.05")
    reserve(ledger.for_agent(LEAD), "r4", "0.05")
    (day,) = ledger.agent_periods(SCOPE, MATH, currency="USD")
    assert day.reserved == D("0.15") and day.available == D("0.15")
    # A run with no agent at all has '' in both columns, and is nobody's.
    reserve(ledger, "r5", "0.05")
    nobody = AgentAllowance(agent_id="writer", day=D("1.00"))
    (day,) = ledger.agent_periods(SCOPE, nobody, currency="USD")
    assert day.reserved == D("0")


# ================================================================ L5: the tree's view
def test_the_tree_says_a_task_no_longer_waits_once_the_deadline_has_passed(
    db, agents, store, clock
):
    parent, (child,) = delegating(agents, store)
    top = store.tree(SCOPE, parent)[0]
    assert top.task_id == parent and top.waiting
    clock.advance(seconds=WAIT - 1)
    assert store.tree(SCOPE, parent)[0].waiting
    clock.advance(seconds=1)
    # The child is still queued. The parent is due, and is not shown as
    # waiting for it.
    assert status(agents, child) == "queued"
    assert not store.tree(SCOPE, parent)[0].waiting
    assert due(agents, agent_id="lead") == parent
