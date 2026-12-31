"""Delegation through the CLI and the worker, in one process (ADR-0021,
slice 1): ``agents create --delegate-to``, the ``delegate`` tool in a
background run, ``agents tree``.

The mock provider delegates when it is asked to ("Ask NAME to ...") and is
offered the tool, and quotes what a delegated task answered when it is shown
that. Nothing here sleeps or depends on today's date.
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from vanthor.cli import budget as budget_cli
from vanthor.cli.main import EXIT_EXECUTION_FAILED, EXIT_OK, EXIT_USAGE, main
from vanthor.gateway.mock import ArithmeticMockProvider
from vanthor.memory.agents import MAX_CHAIN_DEPTH, MAX_CHAIN_TASKS
from vanthor.memory.delegation import MAX_TREE_TASKS
from vanthor.memory.sqlite import LATEST_VERSION, MIGRATIONS
from vanthor.security.secrets import RESERVED_VARIABLES

BUDGET_DAY = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)
ASK = "Ask math to calculate 25 multiplied by 17"
ANSWER = "The result is 425."
# Letters only, so that it can't be part of an ID, a digest or a number.
HARNESS_SECRET = "QJKharnessZVWcanaryXPY"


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
    # Every credential of the harness, whatever its name: a run removes each
    # from what it stores, so none may come from where the tests run.
    for name in RESERVED_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "data" / "vanthor.db"
    monkeypatch.setenv("VANTHOR_DB_PATH", str(path))
    # `delegate` is a built-in name: the operator's allowlist has to hold it.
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
    """``math`` does arithmetic. ``lead`` may hand work to it."""
    ok("agents", "create", "math", "--tool", "calculator", "--description", "arithmetic", "--yes")
    options = lead_options or ("--tool", "calculator")
    ok("agents", "create", "lead", "--tool", "delegate", "--delegate-to", "math", "--yes", *options)


def enqueue(agent: str = "lead", objective: str = ASK) -> str:
    return str(shown("agents", "enqueue", agent, objective)["id"])


def run_due(*options: str) -> tuple[int, dict, str]:
    code, out, err = cli("agents", "run-due", "--json", "--quiet", *options)
    return code, json.loads(out), err


def events(task: str) -> list[dict]:
    return [event for run in shown("agents", "log", task)["runs"] for event in run["events"]]


def audit() -> list[dict]:
    return shown("audit", "list", "--limit", "200")["records"]


# ================================================================ a person stores the list
def test_the_list_of_delegates_is_shown_with_what_it_puts_behind_a_models_choice(db):
    ok("agents", "create", "math", "--tool", "calculator", "--approve", "calculator", "--yes")
    code, _out, err = cli(
        "agents", "create", "lead", "--tool", "delegate", "--delegate-to", "math", "--yes"
    )
    assert code == EXIT_OK
    assert "may delegate to: math" in err
    assert "an objective the model writes" in err
    assert "counted against THIS agent's budget" in err
    # `lead` has no calculator, so delegated work has none either, and the
    # approval `math` holds does not carry over.
    assert "math: tools none; approved beforehand: none" in err
    assert f"{MAX_TREE_TASKS} tasks in all" in err
    stored = shown("agents", "show", "lead")["config"]
    assert stored["delegates"] == ["math"] and stored["tools"] == ["delegate"]
    (record,) = [r for r in audit() if r["data"].get("agent") == "lead"]
    assert record["type"] == "agent.created" and record["data"]["delegates"] == ["math"]
    # An agent that delegates to nobody is recorded as before.
    (plain,) = [r for r in audit() if r["data"].get("agent") == "math"]
    assert "delegates" not in plain["data"]
    # With the tool both have, it is named.
    code, _out, err = cli(
        "agents",
        "update",
        "lead",
        "--tool",
        "delegate",
        "--tool",
        "calculator",
        "--approve",
        "calculator",
        "--yes",
    )
    assert code == EXIT_OK
    assert "math: tools calculator; approved beforehand: calculator" in err
    # An agent that others delegate to says so when it is changed.
    code, _out, err = cli("agents", "update", "math", "--max-iterations", "3", "--yes")
    assert code == EXIT_OK and "agents whose runs may delegate work to it: lead" in err


def test_a_list_that_can_not_be_stored_is_refused_before_the_question(db):
    ok("agents", "create", "math", "--tool", "calculator", "--yes")
    for argv, words in (
        (("agents", "create", "lead", "--delegate-to", "nobody", "--yes"), "there is no agent"),
        (("agents", "create", "lead", "--delegate-to", "lead", "--yes"), "to itself"),
        (("agents", "update", "math", "--delegate-to", "math", "--yes"), "to itself"),
        (
            ("agents", "update", "math", "--delegate-to", "x", "--no-delegates", "--yes"),
            "can't both be given",
        ),
    ):
        code, _out, err = cli(*argv)
        assert code == EXIT_USAGE and words in err, argv
    assert [agent["id"] for agent in shown("agents", "list")["agents"]] == ["math"]
    # Without the tool, the list is stored and the person is told what is missing.
    code, _out, err = cli("agents", "create", "lead", "--delegate-to", "math", "--yes")
    assert code == EXIT_OK and "have no way to delegate" in err
    ok("agents", "update", "lead", "--no-delegates", "--yes")
    assert "delegates" not in shown("agents", "show", "lead")["config"]


def test_the_policy_decides_every_call_and_an_approval_is_stored_with_the_agent(db):
    team()
    assert cli("policy", "deny", "delegate")[0] == EXIT_OK
    lead = enqueue()
    code, summary, _err = run_due()
    # A stored policy with no rule for `delegate`: the call is denied, no
    # task is queued, and the run goes on to its own end.
    assert code == EXIT_OK and [t["status"] for t in summary["tasks"]] == ["completed"]
    assert len(shown("agents", "tasks")["tasks"]) == 1
    assert [e["type"] for e in events(lead)].count("policy.denied") == 1
    # The workspace wants a person to approve it: nobody is there, so it is
    # declined, unless the operator approved it for this agent beforehand.
    assert cli("policy", "require-approval", "delegate", "--yes")[0] == EXIT_OK
    asked = enqueue()
    code, summary, _err = run_due()
    assert code == EXIT_OK and [t["status"] for t in summary["tasks"]] == ["completed"]
    declined = [r for r in audit() if r["type"] == "approval.declined"]
    assert len(declined) == 1 and declined[0]["data"]["tool"] == "delegate"
    assert len(shown("agents", "tree", asked)["tasks"]) == 1
    ok("agents", "update", "lead", "--approve", "delegate", "--yes")
    assert shown("agents", "show", "lead")["config"]["preapproved_from"] == {
        "delegate": "(built-in)"
    }
    enqueue()
    code, summary, _err = run_due()
    assert code == EXIT_OK
    assert [t["status"] for t in summary["tasks"]] == ["delegated", "completed", "completed"]
    granted = [r for r in audit() if r["type"] == "approval.granted"]
    assert len(granted) == 1 and granted[0]["data"]["method"] == "preapproved"


def test_without_the_operators_allowlist_the_tool_is_denied(db, monkeypatch):
    monkeypatch.setenv("VANTHOR_ALLOWED_TOOLS", "calculator")
    team()
    lead = enqueue()
    code, summary, _err = run_due()
    assert code == EXIT_OK and [t["status"] for t in summary["tasks"]] == ["completed"]
    assert len(shown("agents", "tasks")["tasks"]) == 1
    assert "policy.denied" in [e["type"] for e in events(lead)]
    assert not [r for r in audit() if r["actor"] == "delegation"]


# ================================================================ the gate, in one process
def test_a_task_is_delegated_answered_and_finished_with_a_history_to_read(db):
    team()
    lead = enqueue()
    code, summary, err = run_due()
    assert code == EXIT_OK, err
    assert [(t["agent"], t["status"]) for t in summary["tasks"]] == [
        ("lead", "delegated"),
        ("math", "completed"),
        ("lead", "completed"),
    ]
    task = shown("agents", "task", lead)
    (child,) = task["delegated"]
    assert task["status"] == "completed" and task["delegated_by"] is None
    assert task["result"] == f"Agent math answered (task {child['task']}): {ANSWER}"
    assert [run["outcome"] for run in task["runs"]] == ["completed", "completed"]
    assert (task["attempts"], task["max_attempts"]) == (1, 1)
    math = shown("agents", "task", child["task"])
    assert math["objective"] == "calculate 25 multiplied by 17" and math["result"] == ANSWER
    assert math["delegated_by"] == {
        "task": lead,
        "agent": "lead",
        "run": 1,
        "depth": 1,
        "root_task": lead,
        "payer": "lead",
        "wait_until": None,
    }
    # The tree, from either task.
    for asked in (lead, child["task"]):
        tree = shown("agents", "tree", asked)
        assert tree["root"] == lead and tree["audit_record"] is False
        assert [(n["task"], n["agent"], n["status"], n["depth"]) for n in tree["tasks"]] == [
            (lead, "lead", "completed", 0),
            (child["task"], "math", "completed", 1),
        ]
        assert tree["tasks"][1]["delegated_by_task"] == lead
        assert tree["tasks"][1]["delegated_by_run"] == 1
    text = ok("agents", "tree", child["task"])
    assert f"* {'  '}{child['task']}  math  completed  1 run(s)  <- run 1 of {lead}" in text
    assert f"  {lead}  lead  completed  2 run(s)" in text
    assert "not the audit record" in text
    assert f"delegated:  task {child['task']} to agent math, by run 1" in ok("agents", "task", lead)
    assert f"delegated by: run 1 of task {lead}" in ok("agents", "task", child["task"])
    # The logs are linked: the first run's log has the call and the child's
    # ID, the second run's says which answers it was shown.
    logged = events(lead)
    (call,) = [e for e in logged if e["type"] == "tool.requested"]
    assert call["data"]["tool"] == "delegate"
    (told,) = [e for e in logged if e["type"] == "delegation.results"]
    assert told["data"]["results"] == [
        {"task": child["task"], "agent": "math", "status": "completed", "chars": len(ANSWER)}
    ]
    # The audit log: who queued what, and that the first run ended by delegating.
    records = audit()
    queued = [r for r in records if r["type"] == "task.enqueued"]
    assert [r["actor"] for r in queued][1] == "delegation"
    assert queued[1]["data"]["delegated_by_task"] == lead
    assert queued[1]["data"]["objective_digest"]
    finished = [r["data"] for r in records if r["type"] == "task.finished"]
    assert [(f["agent"], f["status"]) for f in finished] == [
        ("lead", "queued"),
        ("math", "completed"),
        ("lead", "completed"),
    ]
    assert "calculate 25" not in json.dumps(records)
    assert cli("audit", "verify")[0] == EXIT_OK


def test_each_start_runs_what_is_due_and_a_waiting_task_is_not(db):
    """One task per start, like cron with --max-tasks 1: the parent's second
    run never comes before its child's."""
    team()
    lead = enqueue()
    order = []
    for _ in range(3):
        code, summary, _err = run_due("--max-tasks", "1")
        assert code == EXIT_OK
        order += [(t["agent"], t["status"]) for t in summary["tasks"]]
        waiting = [n["waiting"] for n in shown("agents", "tree", lead)["tasks"]]
        if len(order) == 1:
            assert waiting == [True, False]
            assert "waits for what it delegated" in ok("agents", "tree", lead)
    assert order == [("lead", "delegated"), ("math", "completed"), ("lead", "completed")]
    code, summary, _err = run_due()
    assert code == EXIT_OK and summary["tasks"] == []


# ================================================================ authority never widens
def test_a_child_gets_only_the_tools_its_parent_had(db):
    """`math` has the calculator and `lead` does not. Delegated work can't
    use it: a run that could not calculate can't get it done by asking."""
    team("--max-iterations", "5")
    lead = enqueue()
    code, _summary, _err = run_due()
    assert code == EXIT_OK
    (child,) = shown("agents", "task", lead)["delegated"]
    (created,) = [e for e in events(child["task"]) if e["type"] == "execution.created"]
    assert created["data"]["tools"] == []
    assert created["data"]["limits"]["max_iterations"] == 5  # the smaller of 5 and 8
    assert "tool.requested" not in [e["type"] for e in events(child["task"])]
    # Asserted on the answers themselves. (A search for the digits "425" in
    # a dump that holds random hex IDs fails every twentieth run.)
    assert "The result is" not in str(shown("agents", "task", child["task"])["result"])
    assert "The result is" not in str(shown("agents", "task", lead)["result"])
    # A task a person queues for `math` itself has its tool as before.
    own = enqueue("math", "Calculate 25 multiplied by 17")
    assert run_due()[0] == EXIT_OK
    (created,) = [e for e in events(own) if e["type"] == "execution.created"]
    assert created["data"]["tools"] == ["calculator"]
    assert shown("agents", "task", own)["result"] == ANSWER


def test_a_child_can_not_delegate_onward_without_its_own_stored_list(db):
    team()
    ok(
        "agents",
        "create",
        "writer",
        "--tool",
        "delegate",
        "--tool",
        "calculator",
        "--delegate-to",
        "math",
        "--yes",
    )
    ok("agents", "update", "lead", "--delegate-to", "writer", "--yes")
    # lead -> writer -> math: three tasks, two deep.
    lead = enqueue("lead", "Ask writer to ask math to calculate 6 times 7")
    code, summary, err = run_due()
    assert code == EXIT_OK, err
    tree = shown("agents", "tree", lead)["tasks"]
    assert [(n["agent"], n["depth"], n["status"]) for n in tree] == [
        ("lead", 0, "completed"),
        ("writer", 1, "completed"),
        ("math", 2, "completed"),
    ]
    assert "The result is 42." in shown("agents", "task", tree[1]["task"])["result"]
    assert len(summary["tasks"]) == 5


def test_a_stored_ceiling_that_can_not_be_read_fails_its_task_and_no_other(db):
    team()
    lead = enqueue()
    assert run_due("--max-tasks", "1")[0] == EXIT_OK
    (child,) = shown("agents", "task", lead)["delegated"]
    raw(db, "UPDATE agent_delegations SET authority = '{\"tools\": 7}'")
    other = enqueue("math", "Calculate 6 times 7")
    code, summary, _err = run_due()
    assert code == EXIT_EXECUTION_FAILED
    by_task = {t["task"]: t for t in summary["tasks"]}
    # It did not run, and the queue went on: the other task, and the parent.
    assert by_task[child["task"]]["status"] == "failed"
    assert by_task[child["task"]]["error_code"] == "invalid_authority"
    assert by_task[other]["status"] == "completed"
    assert by_task[lead]["status"] == "completed"
    assert "execution.created" not in [e["type"] for e in events(child["task"])]
    assert "gave no answer" in shown("agents", "task", lead)["result"]


# ================================================================ whose budget pays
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


def test_delegated_work_is_counted_against_the_delegating_agents_budget(db, tmp_path, monkeypatch):
    prices(tmp_path, monkeypatch)
    team("--tool", "calculator", "--budget-day", "5", "--max-cost", "1")
    lead = enqueue()
    code, _summary, err = run_due()
    assert code == EXIT_OK, err
    (child,) = shown("agents", "task", lead)["delegated"]
    execution = shown("agents", "task", child["task"])["execution_id"]
    # The child's run is `math`'s in the history and `lead`'s in the ledger.
    assert raw(db, "SELECT agent_id FROM usage_runs WHERE execution_id = ?", execution) == [
        ("lead",)
    ]
    assert {row[0] for row in raw(db, "SELECT agent_id FROM usage_runs")} == {"lead"}
    assert [run["agent"] for run in shown("agents", "task", child["task"])["runs"]] == ["math"]


def test_delegated_work_waits_for_a_payer_that_is_off_and_counts_against_both_budgets(
    db, tmp_path, monkeypatch
):
    """Rewritten for slice 2 (ADR-0021, sections 15.4 and 15.5). A specialist
    with a budget of its own is no longer refused: its delegated run is
    counted against both budgets. And a payer that is switched off makes
    the task wait without the start exiting with 1."""
    prices(tmp_path, monkeypatch)
    team("--tool", "calculator", "--budget-day", "5", "--max-cost", "1")
    lead = enqueue()
    assert run_due("--max-tasks", "1")[0] == EXIT_OK
    (child,) = shown("agents", "task", lead)["delegated"]
    # The agent that pays is switched off: its delegated work does not run.
    # A person turned that switch, so it is said and is not a failure.
    ok("agents", "disable", "lead")
    code, summary, err = run_due()
    assert code == EXIT_OK and summary["tasks"] == [] and summary["problems"] == []
    (held,) = summary["held"]
    assert (held["task"], held["agent"]) == (child["task"], "math")
    assert "does not run while an agent it was delegated for is off" in held["message"]
    assert shown("agents", "task", child["task"])["status"] == "queued"
    ok("agents", "enable", "lead", "--yes")
    # The specialist is given a budget of its own after the fact. The task
    # that is queued for it runs, and is counted against both agents.
    ok("agents", "update", "math", "--budget-day", "1", "--max-cost", "1", "--yes")
    code, summary, err = run_due()
    assert code == EXIT_OK, err
    assert [t["status"] for t in summary["tasks"]] == ["completed", "completed"]
    execution = shown("agents", "task", child["task"])["execution_id"]
    assert raw(
        db, "SELECT agent_id, also_agent_id FROM usage_runs WHERE execution_id = ?", execution
    ) == [("lead", "math")]
    # And an agent that has a budget of its own can be delegated to.
    again = enqueue()
    code, summary, err = run_due()
    assert code == EXIT_OK, err
    assert [t["status"] for t in summary["tasks"]] == ["delegated", "completed", "completed"]
    assert len(shown("agents", "tree", again)["tasks"]) == 2
    assert [r for r in audit() if r["type"] == "delegation.refused"] == []
    # What `math` did for `lead` is in math's own budget too.
    (day,) = shown("agents", "show", "math")["budget"]
    assert Decimal(day["spent"]) > 0


# ================================================================ untrusted text
def test_a_secret_in_a_delegated_objective_is_removed_before_it_is_stored(db, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", HARNESS_SECRET)
    complete = ArithmeticMockProvider.complete

    async def delegate_with_secret(self, request):
        response = await complete(self, request)
        for call in response.message.tool_calls:
            if call.name == "delegate":
                call.arguments["task"] += f" for {HARNESS_SECRET}"
        return response

    monkeypatch.setattr(ArithmeticMockProvider, "complete", delegate_with_secret)
    team()
    lead = enqueue("lead", "Ask math to calculate 2 plus 2")
    code, _summary, err = run_due()
    assert code == EXIT_OK, err
    (child,) = shown("agents", "task", lead)["delegated"]
    stored = shown("agents", "task", child["task"])
    assert stored["objective"] == "calculate 2 plus 2 for [secret removed]"
    assert HARNESS_SECRET not in json.dumps(stored)
    assert HARNESS_SECRET not in json.dumps(shown("agents", "log", child["task"]))
    assert HARNESS_SECRET not in json.dumps(audit())
    assert "The result is 4." in shown("agents", "task", lead)["result"]


def test_a_bound_that_is_reached_is_said_to_the_model_and_recorded(db):
    """`math` is not in the list of `solo`'s delegates: the model is told
    no, in the harness's words, and the run goes on."""
    ok("agents", "create", "math", "--tool", "calculator", "--yes")
    ok("agents", "create", "other", "--tool", "calculator", "--yes")
    ok("agents", "create", "solo", "--tool", "delegate", "--delegate-to", "other", "--yes")
    task = enqueue("solo")
    code, summary, _err = run_due()
    assert code == EXIT_OK and [t["status"] for t in summary["tasks"]] == ["completed"]
    (failed,) = [e for e in events(task) if e["type"] == "tool.failed"]
    assert failed["data"]["code"] == "delegation_refused"
    assert "not allowed to delegate to that agent" in failed["data"]["content"]
    (record,) = [r for r in audit() if r["type"] == "delegation.refused"]
    assert record["data"] == {
        "task": task,
        "agent": "solo",
        "run": 1,
        "target": "math",
        "reason": "not_allowed",
    }
    assert len(shown("agents", "tasks")["tasks"]) == 1


# ================================================================ looking changes nothing
def test_looking_at_a_tree_in_an_older_database_migrates_nothing(db, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:10])
        patch.setattr("vanthor.memory.sqlite.LATEST_VERSION", 10)
        patch.setattr("vanthor.memory.sqlite_agents.LATEST_VERSION", 10)
        ok("agents", "create", "math", "--tool", "calculator", "--yes")
        task = enqueue("math", "Calculate 2 plus 2")
    assert raw(db, "PRAGMA user_version") == [(10,)]
    tree = shown("agents", "tree", task)
    assert [n["task"] for n in tree["tasks"]] == [task]
    looked = shown("agents", "task", task)
    assert looked["delegated_by"] is None and looked["delegated"] == []
    assert cli("agents", "tree", "tsk_nothing")[0] == EXIT_EXECUTION_FAILED
    # A change that is refused before its question migrates nothing either.
    assert cli("agents", "update", "math", "--delegate-to", "nobody", "--yes")[0] == EXIT_USAGE
    assert raw(db, "PRAGMA user_version") == [(10,)]
    assert run_due()[0] == EXIT_OK
    assert raw(db, "PRAGMA user_version") == [(LATEST_VERSION,)]
    assert shown("agents", "task", task)["result"] == "The result is 4."


# ================================================================ review fixes (ADR-0021, section 14)
def tasks_of(db: Path) -> list[tuple]:
    return raw(
        db,
        "SELECT id, agent_id, status, chain_root, chain_depth FROM agent_tasks ORDER BY queue_seq",
    )


def test_a_trigger_that_answers_delegated_work_with_more_delegation_ends(db):
    """H1. `lead` may delegate to `math`, and a trigger queues a task for
    `lead` whenever a task of `math` completes. Each mechanism began the
    other's bounds afresh: 240 runs and 80 trees from one task, with no
    refusal, and no end. A delegated task is now part of its parent's chain,
    so the trigger meets the depth the chain already has."""
    team()
    ok(
        "agents",
        "trigger",
        "add",
        "again",
        "math",
        "completed",
        "lead",
        "Ask math to calculate 2 multiplied by 3",
        "--yes",
    )
    first = enqueue()
    runs = 0
    for _start in range(12):
        _code, summary, _err = run_due("--max-tasks", "20")
        runs += len(summary["tasks"])
        if not summary["tasks"]:
            break
    else:
        pytest.fail("the queue never became empty")
    tasks = tasks_of(db)
    # One task a person queued, and what it led to: bounded by the chain.
    assert len(tasks) <= 1 + MAX_CHAIN_TASKS
    assert {status for _id, _agent, status, _root, _depth in tasks} == {"completed"}
    assert tasks[0][0] == first and tasks[0][3:] == ("", 0)
    assert {root for _id, _agent, _status, root, _depth in tasks[1:]} == {first}
    assert max(depth for *_rest, depth in tasks) == MAX_CHAIN_DEPTH
    # Every delegated task has its parent's depth, every follow-up one more.
    assert [(agent, depth) for _id, agent, _status, _root, depth in tasks] == [
        ("lead", 0),
        ("math", 0),
        ("lead", 1),
        ("math", 1),
        ("lead", 2),
        ("math", 2),
        ("lead", 3),
        ("math", 3),
    ]
    # Each task ran once, and each of lead's twice: bounded work.
    assert runs == 12
    # The end is said, not silent: the trigger that would have gone on.
    (skipped,) = [r for r in audit() if r["type"] == "trigger.skipped"]
    assert skipped["data"]["reason"] == "depth_limit"
    assert skipped["data"]["source_task"] == tasks[-1][0]
    # And nothing is left that a later start would pick up.
    code, summary, _err = run_due()
    assert code == EXIT_OK and summary["tasks"] == []
    assert len(tasks_of(db)) == len(tasks)


def test_a_child_held_by_its_tree_does_not_hold_its_agents_other_tasks(db):
    """M1. The agent that pays is switched off. Its delegated task waits,
    at the head of `math`'s queue, and `math`'s own task behind it runs."""
    team()
    lead = enqueue()
    assert run_due("--max-tasks", "1")[0] == EXIT_OK
    (child,) = shown("agents", "task", lead)["delegated"]
    ok("agents", "disable", "lead")
    own = enqueue("math", "Calculate 2 multiplied by 3")
    code, summary, err = cli("agents", "run-due")
    # Rewritten for slice 2 (ADR-0021, section 15.5): a task that waits for
    # a switch a person turned is not a failure of the start, as the tasks
    # of a disabled agent are not. It is said, and the other task ran.
    assert code == EXIT_OK, err
    assert f"{child['task']}  math  waits (not started)" in summary
    assert "which is switched off" in summary
    assert "error:" not in err
    assert f"{own}  math  completed -> completed" in summary
    assert shown("agents", "task", own)["result"] == "The result is 6."
    assert shown("agents", "task", child["task"])["status"] == "queued"
    # Switched on again, the tree goes on.
    ok("agents", "enable", "lead", "--yes")
    code, summary, _err = run_due()
    assert code == EXIT_OK
    assert [t["status"] for t in summary["tasks"]] == ["completed", "completed"]


def test_a_child_whose_payer_has_no_budget_left_does_not_hold_its_agents_other_tasks(
    db, tmp_path, monkeypatch
):
    """M1, for the budget. `lead` pays and has nothing left. The task done
    on its behalf waits. `math`'s own task is not `lead`'s to pay for."""
    prices(tmp_path, monkeypatch)
    team("--tool", "calculator", "--budget-day", "5", "--max-cost", "1")
    lead = enqueue()
    assert run_due("--max-tasks", "1")[0] == EXIT_OK
    (child,) = shown("agents", "task", lead)["delegated"]
    ok("agents", "update", "lead", "--budget-day", "0", "--max-cost", "1", "--yes")
    own = enqueue("math", "Calculate 2 multiplied by 3")
    code, summary, err = run_due()
    assert code == EXIT_EXECUTION_FAILED
    assert [(t["task"], t["status"]) for t in summary["tasks"]] == [(own, "completed")]
    assert [(o["agent"], o["task"]) for o in summary["over_budget"]] == [("lead", child["task"])]
    assert f"task {child['task']} of agent math was not started" in err
    assert shown("agents", "task", child["task"])["status"] == "queued"
    # Rewritten for slice 2 (ADR-0021, section 15.4): a specialist given a
    # budget of its own after the fact is not held any more. With room in
    # both budgets the child runs, and its parent after it.
    ok("agents", "update", "lead", "--budget-day", "5", "--max-cost", "1", "--yes")
    ok("agents", "update", "math", "--budget-day", "5", "--max-cost", "1", "--yes")
    code, summary, err = run_due()
    assert code == EXIT_OK, err
    assert [(t["agent"], t["status"]) for t in summary["tasks"]] == [
        ("math", "completed"),
        ("lead", "completed"),
    ]


def approving_team() -> str:
    """The calculator needs approval in this workspace, and both agents were
    given it beforehand. Returns lead's task, after the run that delegated."""
    ok("policy", "require-approval", "calculator", "--yes")
    ok("policy", "allow", "delegate", "--yes")
    ok("agents", "create", "math", "--tool", "calculator", "--approve", "calculator", "--yes")
    ok(
        "agents",
        "create",
        "lead",
        "--tool",
        "delegate",
        "--tool",
        "calculator",
        "--approve",
        "calculator",
        "--delegate-to",
        "math",
        "--yes",
    )
    lead = enqueue()
    code, summary, err = run_due("--max-tasks", "1")
    assert code == EXIT_OK and [t["status"] for t in summary["tasks"]] == ["delegated"], err
    return lead


def test_an_approval_taken_from_the_delegating_agent_is_taken_from_queued_work(db):
    """M2. The ceiling stored with a delegation is what the asking run could
    do then. A person who revokes afterwards means the work still queued."""
    lead = approving_team()
    (child,) = shown("agents", "task", lead)["delegated"]
    stored = raw(db, "SELECT authority FROM agent_delegations")[0][0]
    assert json.loads(stored)["preapproved_from"] == {"calculator": "(built-in)"}
    ok("agents", "update", "lead", "--no-approve", "--yes")
    assert run_due("--max-tasks", "1")[1]["tasks"][0]["task"] == child["task"]
    # The stored ceiling still says "approved". The run was held to what
    # `lead` may do now: the call was declined, and nothing was calculated.
    assert raw(db, "SELECT authority FROM agent_delegations")[0][0] == stored
    kinds = [e["type"] for e in events(child["task"])]
    assert "approval.resolved" in kinds and "tool.completed" not in kinds
    assert shown("agents", "task", child["task"])["result"] != ANSWER
    approvals = [r for r in audit() if r["type"].startswith("approval.")]
    assert [r["type"] for r in approvals] == ["approval.declined"]


def test_a_tool_or_a_limit_taken_from_the_delegating_agent_is_taken_from_queued_work(db):
    lead = approving_team()
    (child,) = shown("agents", "task", lead)["delegated"]
    ok(
        "agents",
        "update",
        "lead",
        "--no-approve",
        "--tool",
        "delegate",
        "--max-iterations",
        "3",
        "--yes",
    )
    assert shown("agents", "show", "lead")["config"]["tools"] == ["delegate"]
    assert run_due("--max-tasks", "1")[1]["tasks"][0]["task"] == child["task"]
    (created,) = [e for e in events(child["task"]) if e["type"] == "execution.created"]
    assert created["data"]["tools"] == []
    assert created["data"]["limits"]["max_iterations"] == 3
    assert "tool.requested" not in [e["type"] for e in events(child["task"])]


def test_a_retry_of_delegated_work_does_not_get_back_what_the_delegating_agent_lost(db):
    team()
    ok("agents", "update", "math", "--max-iterations", "1", "--max-attempts", "2", "--yes")
    lead = enqueue()
    run_due("--max-tasks", "1")
    (child,) = shown("agents", "task", lead)["delegated"]
    run_due("--max-tasks", "1", "--retry-delay", "0")
    stored = shown("agents", "task", child["task"])
    assert (stored["status"], stored["attempts"]) == ("queued", 1)
    ok("agents", "update", "lead", "--tool", "delegate", "--yes")
    run_due("--max-tasks", "1", "--retry-delay", "0")
    assert shown("agents", "task", child["task"])["attempts"] == 2
    created = [e for e in events(child["task"]) if e["type"] == "execution.created"]
    assert [entry["data"]["tools"] for entry in created] == [["calculator"], []]


def test_a_withdrawn_delegation_fails_the_work_that_is_still_queued(db):
    """M2, the list itself. `lead` may no longer ask `math`: what it asked
    and `math` has not begun is not done. Failed, not left waiting: the
    parent then runs again and is told, instead of waiting for ever."""
    lead = approving_team()
    (child,) = shown("agents", "task", lead)["delegated"]
    ok("agents", "update", "lead", "--no-delegates", "--yes")
    own = enqueue("math", "Calculate 2 multiplied by 3")
    code, summary, _err = run_due()
    assert code == EXIT_EXECUTION_FAILED
    by_task = {t["task"]: t for t in summary["tasks"]}
    assert (by_task[child["task"]]["status"], by_task[child["task"]]["error_code"]) == (
        "failed",
        "delegation_revoked",
    )
    assert "execution.created" not in [e["type"] for e in events(child["task"])]
    assert "withdrawn" in shown("agents", "task", child["task"])["error_message"]
    assert by_task[own]["status"] == "completed"
    # The parent did not wait for ever: it ran again and was told. (It can
    # calculate, and can't delegate any more, so it answered by itself.)
    assert by_task[lead]["status"] == "completed"
    (told,) = [e for e in events(lead) if e["type"] == "delegation.results"]
    assert [(r["task"], r["status"]) for r in told["data"]["results"]] == [
        (child["task"], "failed")
    ]
    assert shown("agents", "task", lead)["result"] == ANSWER


def test_a_delegation_row_that_can_not_be_read_fails_its_task_and_is_shown_as_that(db):
    """M3. The row was never failed: the child stayed queued, `math`'s
    queue was passed over at every start, the parent waited for ever, and
    `agents task` and `agents tree` ended with an error."""
    team()
    lead = enqueue()
    assert run_due("--max-tasks", "1")[0] == EXIT_OK
    (child,) = shown("agents", "task", lead)["delegated"]
    raw(db, "UPDATE agent_delegations SET created_at = 'not a date'")
    own = enqueue("math", "Calculate 2 multiplied by 3")
    # Looking still works, and says what is wrong.
    looked = shown("agents", "task", child["task"])
    assert looked["delegated_by"]["unreadable"] is True
    assert "not known" in ok("agents", "task", child["task"])
    assert shown("agents", "task", lead)["delegated"] == [
        {"task": child["task"], "agent": "math", "run": 1, "status": "unreadable"}
    ]
    for asked in (lead, child["task"]):
        nodes = shown("agents", "tree", asked)["tasks"]
        assert [(n["task"], n["unreadable"]) for n in nodes] == [
            (lead, False),
            (child["task"], True),
        ]
    assert "can't be read" in ok("agents", "tree", lead)
    code, summary, _err = run_due()
    assert code == EXIT_EXECUTION_FAILED
    by_task = {t["task"]: t for t in summary["tasks"]}
    assert (by_task[child["task"]]["status"], by_task[child["task"]]["error_code"]) == (
        "failed",
        "invalid_delegation",
    )
    assert "execution.created" not in [e["type"] for e in events(child["task"])]
    # The specialist's own task ran, and the parent did not wait for ever:
    # it ran again, and was shown nothing of a child it can't be sure of.
    assert by_task[own]["status"] == "completed"
    assert by_task[lead]["status"] == "completed"
    assert shown("agents", "task", lead)["result"] == (
        f"Agent math gave no answer (task {child['task']} is unreadable)."
    )
    code, summary, _err = run_due()
    assert code == EXIT_OK and summary["tasks"] == []


def test_a_person_is_shown_where_a_list_leads_beyond_the_agent_it_names(db):
    """L1. `lead` lists `writer`, and `writer` lists `math`: a run of `lead`
    can reach `math`, which its own list does not name."""
    ok("agents", "create", "math", "--tool", "calculator", "--yes")
    ok(
        "agents",
        "create",
        "writer",
        "--tool",
        "delegate",
        "--tool",
        "calculator",
        "--delegate-to",
        "math",
        "--yes",
    )
    code, _out, err = cli(
        "agents",
        "create",
        "lead",
        "--tool",
        "delegate",
        "--tool",
        "calculator",
        "--delegate-to",
        "writer",
        "--yes",
    )
    assert code == EXIT_OK
    assert "writer: tools delegate, calculator; approved beforehand: none" in err
    assert (
        "and through writer, whose own list names it: math, with tools calculator; "
        "approved beforehand: none" in err
    )
    # Without the tool to pass work on with, `writer` is where it ends.
    code, _out, err = cli(
        "agents", "create", "other", "--tool", "calculator", "--delegate-to", "writer", "--yes"
    )
    assert code == EXIT_OK and "and through writer" not in err


def test_a_run_that_delegated_is_not_recorded_as_an_attempt(db):
    """L2. The attempt is given back. The run's row and the audit record
    said `counted` all the same."""
    team()
    lead = enqueue()
    assert run_due()[0] == EXIT_OK
    runs = {run["run"]: run for run in shown("agents", "task", lead)["runs"]}
    assert (runs[1]["outcome"], runs[1]["counted"]) == ("completed", False)
    assert (runs[2]["outcome"], runs[2]["counted"]) == ("completed", True)
    ended = [
        r["data"] for r in audit() if r["type"] == "task.finished" and r["data"]["task"] == lead
    ]
    assert [(r["run"], r["counted"], r["status"]) for r in ended] == [
        (1, False, "queued"),
        (2, True, "completed"),
    ]
    text = ok("agents", "task", lead)
    assert "[delegated]" in text and "[handed back]" not in text
    # It is a run all the same: the metrics count what it did.
    (metrics,) = [m for m in shown("agents", "metrics")["agents"] if m["agent"] == "lead"]
    assert (metrics["runs"], metrics["completed"], metrics["handed_back"]) == (2, 2, 0)
