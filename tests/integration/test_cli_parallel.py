"""Parallel children and waiting through the CLI and the worker, in one
process (ADR-0021, slice 2, section 15): several children from one run,
``--wait-at-most``, ``agents cancel --tree``, and a delegated run counted
against two budgets.

The mock provider hands over each part of "Ask A to ... and also ask B to
..." with a call of its own, and quotes what each delegated task answered.
Nothing here sleeps or depends on today's date: a deadline that has passed
is a stored moment set into the past.
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from vanthor.cli import budget as budget_cli
from vanthor.cli import worker
from vanthor.cli.main import EXIT_EXECUTION_FAILED, EXIT_OK, EXIT_USAGE, main
from vanthor.memory.delegation import MAX_DELEGATIONS_PER_RUN
from vanthor.security.secrets import RESERVED_VARIABLES

BUDGET_DAY = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)
LONG_AGO = "2020-01-01T00:00:00.000000+00:00"
BOTH = "Ask math to calculate 25 multiplied by 17 and also ask writer to calculate 2 plus 2"


def cli(*argv: str):
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), stdout=out, stderr=err, stdin=io.StringIO())
    return code, out.getvalue(), err.getvalue()


def ok(*argv: str) -> str:
    code, out, err = cli(*argv)
    assert code == EXIT_OK, err
    return out


def shown(*argv: str) -> dict:
    return json.loads(ok(*argv, "--json"))


@pytest.fixture(autouse=True)
def db(monkeypatch, tmp_path: Path) -> Path:
    for key in list(os.environ):
        if key.startswith(("VANTHOR_", "ANTHROPIC_", "OPENAI_", "OLLAMA_")):
            monkeypatch.delenv(key)
    for name in RESERVED_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "data" / "vanthor.db"
    monkeypatch.setenv("VANTHOR_DB_PATH", str(path))
    monkeypatch.setenv("VANTHOR_ALLOWED_TOOLS", "calculator,delegate")
    monkeypatch.setattr(budget_cli, "now", lambda: BUDGET_DAY)
    return path


def raw(db: Path, sql: str, *params: object) -> list[tuple]:
    connection = sqlite3.connect(db)
    try:
        rows = connection.execute(sql, params).fetchall()
        connection.commit()
        return rows
    finally:
        connection.close()


def team(*lead_options: str) -> None:
    """``math`` and ``writer`` calculate. ``lead`` may hand work to both."""
    ok("agents", "create", "math", "--tool", "calculator", "--yes")
    ok("agents", "create", "writer", "--tool", "calculator", "--yes")
    ok(
        "agents",
        "create",
        "lead",
        "--tool",
        "delegate",
        "--tool",
        "calculator",
        "--delegate-to",
        "math",
        "--delegate-to",
        "writer",
        "--yes",
        *lead_options,
    )


def enqueue(agent: str = "lead", objective: str = BOTH) -> str:
    return str(shown("agents", "enqueue", agent, objective)["id"])


def run_due(*options: str) -> tuple[int, dict, str]:
    code, out, err = cli("agents", "run-due", "--json", "--quiet", *options)
    return code, json.loads(out), err


def audit() -> list[dict]:
    return shown("audit", "list", "--limit", "200")["records"]


def prices(tmp_path: Path, monkeypatch) -> None:
    entry = {
        "provider": "mock",
        "model": "mock-arithmetic-1",
        "input_per_million": "1",
        "output_per_million": "1",
    }
    path = tmp_path / "prices.json"
    path.write_text(json.dumps({"currency": "USD", "prices": [entry]}), encoding="utf-8")
    monkeypatch.setenv("VANTHOR_PRICE_TABLE", str(path))


# ================================================================ several children
def test_one_run_hands_work_to_two_agents_and_its_next_run_is_shown_both_answers(db):
    team()
    lead = enqueue()
    code, summary, err = run_due()
    assert code == EXIT_OK, err
    assert [(t["agent"], t["status"]) for t in summary["tasks"]] == [
        ("lead", "delegated"),
        ("math", "completed"),
        ("writer", "completed"),
        ("lead", "completed"),
    ]
    task = shown("agents", "task", lead)
    first, second = task["delegated"]
    assert [(c["agent"], c["run"], c["status"]) for c in (first, second)] == [
        ("math", 1, "completed"),
        ("writer", 1, "completed"),
    ]
    assert task["result"] == (
        f"Agent math answered (task {first['task']}): The result is 425. "
        f"Agent writer answered (task {second['task']}): The result is 4."
    )
    assert [run["outcome"] for run in task["runs"]] == ["completed", "completed"]
    tree = shown("agents", "tree", lead)
    assert tree["bounds"]["per_run"] == MAX_DELEGATIONS_PER_RUN
    assert [(n["agent"], n["depth"], n["delegated_by_run"]) for n in tree["tasks"]] == [
        ("lead", 0, None),
        ("math", 1, 1),
        ("writer", 1, 1),
    ]
    logged = [e for run in shown("agents", "log", lead)["runs"] for e in run["events"]]
    assert [e["data"]["tool"] for e in logged if e["type"] == "tool.requested"] == [
        "delegate",
        "delegate",
    ]
    (told,) = [e for e in logged if e["type"] == "delegation.results"]
    assert [(r["agent"], r["status"]) for r in told["data"]["results"]] == [
        ("math", "completed"),
        ("writer", "completed"),
    ]
    finished = [r["data"] for r in audit() if r["type"] == "task.finished"]
    assert (finished[0]["status"], finished[0]["delegated"]) == ("queued", 2)
    assert cli("audit", "verify")[0] == EXIT_OK


def test_a_run_that_asks_for_more_than_it_may_is_told_so_and_the_rest_is_done(db):
    team()
    asks = [f"ask math to calculate {n} plus {n}" for n in range(1, MAX_DELEGATIONS_PER_RUN + 2)]
    lead = enqueue(objective=" and also ".join(asks).capitalize())
    code, _summary, err = run_due()
    assert code == EXIT_OK, err
    task = shown("agents", "task", lead)
    assert len(task["delegated"]) == MAX_DELEGATIONS_PER_RUN
    assert task["status"] == "completed"
    (refused,) = [r["data"] for r in audit() if r["type"] == "delegation.refused"]
    assert (refused["reason"], refused["task"], refused["target"]) == ("run_limit", lead, "math")
    assert len(shown("agents", "tree", lead)["tasks"]) == 1 + MAX_DELEGATIONS_PER_RUN


# ================================================================ a deadline for waiting
def test_how_long_an_agent_waits_is_stored_by_a_person_and_shown(db):
    team("--wait-at-most", "30m")
    assert shown("agents", "show", "lead")["config"]["wait_at_most_seconds"] == 1800.0
    assert "waits at most: 30m for a task it delegated" in ok("agents", "show", "lead")
    (record,) = [r for r in audit() if r["data"].get("agent") == "lead"]
    assert record["data"]["wait_at_most_seconds"] == 1800.0
    # An agent without one is stored and recorded as before.
    assert "wait_at_most_seconds" not in shown("agents", "show", "math")["config"]
    (plain,) = [r for r in audit() if r["data"].get("agent") == "math"]
    assert "wait_at_most_seconds" not in plain["data"]
    code, _out, err = cli("agents", "update", "lead", "--wait-at-most", "2h", "--yes")
    assert code == EXIT_OK and "a task waits at most 2h for each task it delegated" in err
    for bad in ("10s", "0m", "8d", "soon", "1.5h", "-1h"):
        code, _out, err = cli("agents", "update", "lead", f"--wait-at-most={bad}", "--yes")
        assert code == EXIT_USAGE and "from 1m to 7d" in err, bad
    code, _out, err = cli(
        "agents", "update", "lead", "--wait-at-most", "1h", "--no-wait-limit", "--yes"
    )
    assert code == EXIT_USAGE and "can't both be given" in err
    assert shown("agents", "show", "lead")["config"]["wait_at_most_seconds"] == 7200.0
    code, _out, err = cli("agents", "update", "lead", "--no-wait-limit", "--yes")
    assert code == EXIT_OK and "a task waits until everything it delegated is over" in err
    assert "wait_at_most_seconds" not in shown("agents", "show", "lead")["config"]


def test_a_task_past_its_deadline_is_run_again_and_what_it_left_queued_is_cancelled(db):
    team("--wait-at-most", "1h")
    lead = enqueue()
    assert run_due("--max-tasks", "1")[0] == EXIT_OK
    math, writer = shown("agents", "task", lead)["delegated"]
    assert shown("agents", "task", writer["task"])["delegated_by"]["wait_until"] is not None
    # `writer` is switched off, so its task stays queued. `math` answers.
    ok("agents", "disable", "writer")
    code, summary, err = run_due()
    assert code == EXIT_OK, err
    assert [(t["agent"], t["status"]) for t in summary["tasks"]] == [("math", "completed")]
    waiting = shown("agents", "tree", lead)["tasks"]
    assert [(n["agent"], n["status"], n["waiting"]) for n in waiting] == [
        ("lead", "queued", True),
        ("math", "completed", False),
        ("writer", "queued", False),
    ]
    assert "waited for until" in ok("agents", "tree", lead)
    # The hour goes by: the stored deadline is in the past.
    raw(db, "UPDATE agent_delegations SET wait_until = ?", LONG_AGO)
    code, summary, err = run_due()
    assert code == EXIT_OK, err
    (entry,) = summary["tasks"]
    assert (entry["agent"], entry["status"]) == ("lead", "completed")
    assert entry["abandoned"] == [writer["task"]]
    task = shown("agents", "task", lead)
    assert task["result"] == (
        f"Agent math answered (task {math['task']}): The result is 425. "
        f"Agent writer gave no answer (task {writer['task']} is queued)."
    )
    assert shown("agents", "task", writer["task"])["status"] == "cancelled"
    told = [
        e
        for run in shown("agents", "log", lead)["runs"]
        for e in run["events"]
        if e["type"] == "delegation.results"
    ]
    assert [(r["agent"], r["status"], r["chars"]) for r in told[-1]["data"]["results"]] == [
        ("math", "completed", len("The result is 425.")),
        ("writer", "queued", 0),
    ]
    (cancelled,) = [r for r in audit() if r["type"] == "task.cancelled"]
    assert cancelled["actor"] == "worker"
    assert cancelled["data"]["because"] == "parent_completed"
    assert cancelled["data"]["task"] == writer["task"] and cancelled["data"]["above"] == lead
    assert cli("audit", "verify")[0] == EXIT_OK
    # Switched on again, nothing of that tree is left to run.
    ok("agents", "enable", "writer", "--yes")
    code, summary, _err = run_due()
    assert code == EXIT_OK and summary["tasks"] == []


# ================================================================ cancelling a tree
def test_a_person_cancels_a_tree_with_one_command(db):
    team()
    lead = enqueue()
    assert run_due("--max-tasks", "1")[0] == EXIT_OK
    math, writer = shown("agents", "task", lead)["delegated"]
    # Without --tree, as before: the task is cancelled and its children are
    # left, and the command says so.
    out = ok("agents", "cancel", lead)
    assert f"Cancelled task {lead}" in out
    assert "2 task(s) it delegated are not over and were left as they are" in out
    assert f"agents cancel {lead} --tree" in out
    assert shown("agents", "task", math["task"])["status"] == "queued"
    # With it, named by the task that is already over.
    out = ok("agents", "cancel", lead, "--tree")
    assert "Cancelled 2 queued task(s) of the tree below" in out
    assert math["task"] in out and writer["task"] in out
    statuses = [n["status"] for n in shown("agents", "tree", lead)["tasks"]]
    assert statuses == ["cancelled", "cancelled", "cancelled"]
    assert "Nothing was queued at or below" in ok("agents", "cancel", lead, "--tree")
    cancelled = [r["data"] for r in audit() if r["type"] == "task.cancelled"]
    assert [c.get("because") for c in cancelled] == [None, "tree_cancelled", "tree_cancelled"]
    code, summary, _err = run_due()
    assert code == EXIT_OK and summary["tasks"] == []
    assert cli("agents", "cancel", "tsk_nothing", "--tree")[0] == EXIT_EXECUTION_FAILED
    assert cli("audit", "verify")[0] == EXIT_OK


# ================================================================ two budgets
def test_a_specialist_with_no_room_in_its_own_budget_is_passed_over_as_an_agent(
    db, tmp_path, monkeypatch
):
    prices(tmp_path, monkeypatch)
    team()
    ok("agents", "update", "math", "--budget-day", "0", "--max-cost", "1", "--yes")
    lead = enqueue(objective="Ask math to calculate 25 multiplied by 17")
    own = enqueue("math", "Calculate 2 multiplied by 3")
    code, summary, err = run_due()
    # `lead` delegates: the budget is not a reason to refuse any more. But
    # no run of `math` is admitted, for `lead` or for itself.
    assert code == EXIT_EXECUTION_FAILED
    assert [(t["agent"], t["status"]) for t in summary["tasks"]] == [("lead", "delegated")]
    assert [o["agent"] for o in summary["over_budget"]] == ["math"]
    assert "agent math was passed over and its tasks stay queued" in err
    (child,) = shown("agents", "task", lead)["delegated"]
    assert shown("agents", "task", child["task"])["status"] == "queued"
    ok("agents", "update", "math", "--budget-day", "5", "--max-cost", "1", "--yes")
    code, summary, err = run_due()
    assert code == EXIT_OK, err
    assert sorted((t["agent"], t["status"]) for t in summary["tasks"]) == [
        ("lead", "completed"),
        ("math", "completed"),
        ("math", "completed"),
    ]
    rows = raw(db, "SELECT agent_id, also_agent_id FROM usage_runs ORDER BY started_at")
    assert ("lead", "math") in rows and ("math", "") in rows
    assert shown("agents", "task", own)["result"] == "The result is 6."


def test_a_reservation_refused_for_the_specialists_budget_holds_the_specialist(
    db, tmp_path, monkeypatch
):
    """Two workers can both see room. The reservation decides, under the
    lock, against both budgets, and the worker reads which one it was."""
    prices(tmp_path, monkeypatch)
    team("--budget-day", "5", "--max-cost", "1")
    lead = enqueue(objective="Ask math to calculate 25 multiplied by 17")
    assert run_due("--max-tasks", "1")[0] == EXIT_OK
    (child,) = shown("agents", "task", lead)["delegated"]
    ok("agents", "update", "math", "--budget-day", "0", "--max-cost", "1", "--yes")
    look, looked = worker._look_at_budget, {"armed": False}

    def no_early_look(settings, scope, agent):
        # As if this worker had looked a moment before the budget changed.
        if looked["armed"]:
            look(settings, scope, agent)

    def without_the_look(parts, scope, agent, *, also=None):
        looked["armed"] = True
        assert also is not None and parts.spending is not None
        return replace(
            parts,
            spending=parts.spending.for_agent(
                worker._allowance(agent), also=worker._allowance(also)
            ),
        )

    monkeypatch.setattr(worker, "_look_at_budget", no_early_look)
    monkeypatch.setattr(worker, "_for_agent", without_the_look)
    code, summary, err = run_due()
    assert code == EXIT_EXECUTION_FAILED
    assert [(t["task"], t["error_code"], t["status"]) for t in summary["tasks"]] == [
        (child["task"], "agent_budget", "queued")
    ]
    assert [o["agent"] for o in summary["over_budget"]] == ["math"]
    assert f"agent math was passed over after task {child['task']} was handed back" in err
    assert raw(db, "SELECT COUNT(*) FROM usage_runs WHERE also_agent_id = 'math'") == [(0,)]


def test_a_reservation_refused_for_the_payers_budget_holds_the_task_and_not_the_specialist(
    db, tmp_path, monkeypatch
):
    """The other branch (review of slice 2): the specialist has a budget of
    its own with room, and it is the paying agent's that refuses. Whose it
    was is what the reservation said, so only the delegated task waits and
    the specialist's own work goes on."""
    prices(tmp_path, monkeypatch)
    team("--budget-day", "5", "--max-cost", "1")
    ok("agents", "update", "math", "--budget-day", "5", "--max-cost", "1", "--yes")
    lead = enqueue(objective="Ask math to calculate 25 multiplied by 17")
    assert run_due("--max-tasks", "1")[0] == EXIT_OK
    (child,) = shown("agents", "task", lead)["delegated"]
    own = enqueue("math", "Calculate 2 multiplied by 3")
    ok("agents", "update", "lead", "--budget-day", "0", "--max-cost", "1", "--yes")
    # As if this worker had looked a moment before the budget changed: the
    # looks see nothing, and the reservation decides.
    monkeypatch.setattr(worker, "_look_at_budget", lambda settings, scope, agent: None)

    def without_the_look(parts, scope, agent, *, also=None):
        if also is None:
            return replace(parts, spending=parts.spending.for_agent(worker._allowance(agent)))
        return replace(
            parts,
            spending=parts.spending.for_agent(
                worker._allowance(agent), also=worker._allowance(also)
            ),
        )

    monkeypatch.setattr(worker, "_for_agent", without_the_look)
    code, summary, err = run_due()
    assert code == EXIT_EXECUTION_FAILED
    assert [(t["task"], t["error_code"], t["status"]) for t in summary["tasks"]] == [
        (child["task"], "agent_budget", "queued"),
        (own, None, "completed"),
    ]
    assert summary["over_budget"] == []
    assert f"task {child['task']} of agent math was not started and is still queued" in err
    assert "agent math was passed over" not in err
    assert shown("agents", "task", own)["result"] == "The result is 6."


def test_a_run_two_levels_down_is_counted_against_the_top_and_the_agent_that_ran_it(
    db, tmp_path, monkeypatch
):
    prices(tmp_path, monkeypatch)
    ok("agents", "create", "math", "--tool", "calculator", "--yes")
    ok(
        "agents", "create", "writer", "--tool", "delegate", "--tool", "calculator",
        "--delegate-to", "math", "--yes",
    )  # fmt: skip
    ok(
        "agents", "create", "lead", "--tool", "delegate", "--tool", "calculator",
        "--delegate-to", "writer", "--budget-day", "5", "--max-cost", "1", "--yes",
    )  # fmt: skip
    lead = enqueue(objective="Ask writer to ask math to calculate 6 times 7")
    code, _summary, err = run_due()
    assert code == EXIT_OK, err
    tree = shown("agents", "tree", lead)["tasks"]
    assert [(n["agent"], n["depth"], n["status"]) for n in tree] == [
        ("lead", 0, "completed"),
        ("writer", 1, "completed"),
        ("math", 2, "completed"),
    ]
    # Who pays is the task at the top, however deep the work is, and the
    # second name is the agent that ran it, not the one that asked.
    execution = shown("agents", "task", tree[2]["task"])["execution_id"]
    assert raw(
        db, "SELECT agent_id, also_agent_id FROM usage_runs WHERE execution_id = ?", execution
    ) == [("lead", "math")]
    rows = raw(db, "SELECT agent_id, also_agent_id, COUNT(*) FROM usage_runs GROUP BY 1, 2")
    assert sorted(rows) == [("lead", "", 2), ("lead", "math", 1), ("lead", "writer", 2)]


# ================================================================ work for nobody
def other_worker_claims(db: Path, task_id: str) -> None:
    """Another worker has the task: claimed through the store, in this
    process, with the store's own clock."""
    from vanthor.memory import Scope
    from vanthor.memory.sqlite_agents import SQLiteAgentStore

    store, scope = SQLiteAgentStore(db), Scope(user_id="local", workspace_id="default")
    (found,) = raw(db, "SELECT user_id, workspace_id FROM agent_tasks WHERE id = ?", task_id)
    scope = Scope(user_id=found[0], workspace_id=found[1])
    task = store.get_task(scope, task_id)
    assert task is not None
    agent = store.get_agent(scope, task.agent_id)
    assert agent is not None
    assert store.claim(scope, task_id, worker="wrk_other", agent_revision=agent.revision)


def test_a_child_left_running_is_reported_and_is_not_queued_again_when_its_worker_dies(db):
    team("--wait-at-most", "1h")
    ok("agents", "update", "math", "--max-attempts", "3", "--yes")
    lead = enqueue(objective="Ask math to calculate 25 multiplied by 17")
    assert run_due("--max-tasks", "1")[0] == EXIT_OK
    (child,) = shown("agents", "task", lead)["delegated"]
    other_worker_claims(db, child["task"])
    raw(db, "UPDATE agent_delegations SET wait_until = ?", LONG_AGO)
    code, summary, err = run_due()
    assert code == EXIT_OK, err
    (entry,) = summary["tasks"]
    assert (entry["agent"], entry["status"]) == ("lead", "completed")
    assert entry["left_running"] == [child["task"]] and "abandoned" not in entry
    assert shown("agents", "task", child["task"])["status"] == "running"
    # The other worker never reports. Its lease runs out.
    raw(db, "UPDATE agent_tasks SET lease_expires_at = ? WHERE id = ?", LONG_AGO, child["task"])
    code, out, err = cli("agents", "run-due")
    # Taken back with attempts left, and not queued again: its parent is
    # over. Nothing failed that anybody waits for, so the start exits 0.
    assert code == EXIT_OK, err
    assert "cancelled, not queued again: the task that delegated it completed" in out + err
    task = shown("agents", "task", child["task"])
    assert (task["status"], task["error_code"]) == ("cancelled", "parent_completed")
    last = [r for r in audit() if r["type"] == "task.cancelled"][-1]
    assert last["data"]["because"] == "parent_completed" and last["data"]["above"] == lead
    assert cli("audit", "verify")[0] == EXIT_OK


def test_cancelling_a_tree_says_what_becomes_of_a_task_that_is_running(db):
    team()
    lead = enqueue()
    assert run_due("--max-tasks", "1")[0] == EXIT_OK
    math, writer = shown("agents", "task", lead)["delegated"]
    other_worker_claims(db, writer["task"])
    out = ok("agents", "cancel", lead, "--tree")
    assert "Cancelled 2 queued task(s)" in out and math["task"] in out
    assert f"still running and not stopped: {writer['task']}" in out
    assert "cancelled instead of queued again" in out
    tree = {n["task"]: n for n in shown("agents", "tree", lead)["tasks"]}
    assert tree[writer["task"]]["status"] == "running"
    assert tree[writer["task"]]["error_code"] == "tree_cancelled"


def test_a_run_that_delegates_for_a_parent_that_is_over_ends_its_task_and_is_no_failure(db):
    ok("agents", "create", "math", "--tool", "calculator", "--yes")
    ok(
        "agents", "create", "writer", "--tool", "delegate", "--tool", "calculator",
        "--delegate-to", "math", "--yes",
    )  # fmt: skip
    ok(
        "agents", "create", "lead", "--tool", "delegate", "--tool", "calculator",
        "--delegate-to", "writer", "--wait-at-most", "1h", "--yes",
    )  # fmt: skip
    lead = enqueue(objective="Ask writer to ask math to calculate 6 times 7")
    assert run_due("--max-tasks", "1")[0] == EXIT_OK
    (child,) = shown("agents", "task", lead)["delegated"]
    # `writer` is off and the hour goes by: `lead` answers without it.
    ok("agents", "disable", "writer")
    raw(db, "UPDATE agent_delegations SET wait_until = ?", LONG_AGO)
    code, summary, err = run_due()
    assert code == EXIT_OK, err
    assert summary["tasks"][0]["abandoned"] == [child["task"]]
    # A person puts the cancelled task back. It gets its run, and the run
    # delegates. Its task would wait for an answer nobody will read: it is
    # cancelled instead, with what it delegated, and nothing failed.
    ok("agents", "enable", "writer", "--yes")
    ok("agents", "retry", child["task"])
    code, summary, err = run_due()
    assert code == EXIT_OK, err
    (entry,) = summary["tasks"]
    assert (entry["agent"], entry["state"], entry["status"]) == ("writer", "completed", "cancelled")
    assert entry["cancelled_because"] == "parent_completed"
    (grandchild,) = entry["abandoned"]
    statuses = [n["status"] for n in shown("agents", "tree", lead)["tasks"]]
    assert statuses == ["completed", "cancelled", "cancelled"]
    assert shown("agents", "task", grandchild)["status"] == "cancelled"
    code, summary, _err = run_due()
    assert code == EXIT_OK and summary["tasks"] == []
    assert cli("audit", "verify")[0] == EXIT_OK
