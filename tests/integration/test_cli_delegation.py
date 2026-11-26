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
from pathlib import Path

import pytest

from vanthor.cli import budget as budget_cli
from vanthor.cli.main import EXIT_EXECUTION_FAILED, EXIT_OK, EXIT_USAGE, main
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
    assert "425" not in json.dumps(shown("agents", "task", lead))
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


def test_delegated_work_does_not_run_when_it_could_be_held_to_no_budget(db, tmp_path, monkeypatch):
    prices(tmp_path, monkeypatch)
    team("--tool", "calculator", "--budget-day", "5", "--max-cost", "1")
    lead = enqueue()
    assert run_due("--max-tasks", "1")[0] == EXIT_OK
    (child,) = shown("agents", "task", lead)["delegated"]
    # The specialist is given a budget of its own after the fact: one run
    # can't be counted against two, so it is not started.
    ok("agents", "update", "math", "--budget-day", "1", "--max-cost", "1", "--yes")
    code, summary, err = run_due()
    assert code == EXIT_EXECUTION_FAILED and summary["tasks"] == []
    assert "can't be counted against two budgets" in err
    assert shown("agents", "task", child["task"])["status"] == "queued"
    ok("agents", "update", "math", "--no-budget", "--yes")
    # The agent that pays is switched off: its delegated work does not run.
    ok("agents", "disable", "lead")
    code, summary, err = run_due()
    assert code == EXIT_EXECUTION_FAILED and summary["tasks"] == []
    assert "does not run without the agent that pays" in err
    ok("agents", "enable", "lead", "--yes")
    code, summary, _err = run_due()
    assert code == EXIT_OK
    assert [t["status"] for t in summary["tasks"]] == ["completed", "completed"]
    # And nothing is delegated to an agent that has a budget of its own.
    ok("agents", "update", "math", "--budget-day", "1", "--max-cost", "1", "--yes")
    refused = enqueue()
    code, summary, _err = run_due()
    assert [t["status"] for t in summary["tasks"]] == ["completed"]
    assert len(shown("agents", "tree", refused)["tasks"]) == 1
    (record,) = [r for r in audit() if r["type"] == "delegation.refused"]
    assert record["data"]["reason"] == "target_budget" and record["data"]["task"] == refused


# ================================================================ untrusted text
def test_a_secret_in_a_delegated_objective_is_removed_before_it_is_stored(db, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", HARNESS_SECRET)
    team()
    lead = enqueue("lead", f"Ask math to calculate 2 plus 2 for {HARNESS_SECRET}")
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
