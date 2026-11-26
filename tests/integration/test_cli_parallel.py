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
