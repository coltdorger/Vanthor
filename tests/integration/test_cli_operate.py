"""Operating agents through the CLI: ``agents prune``, ``agents metrics
--by`` and an agent's own budget (ADR-0020, slice 4).

"Old" is decided by the test: the moment a prune counts back from is handed
in (``prune.now``). Nothing here sleeps, waits or depends on today's date.
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.plugin_helpers import Tty
from vanthor.cli import prune as prune_cli
from vanthor.cli import worker
from vanthor.cli.main import EXIT_EXECUTION_FAILED, EXIT_OK, EXIT_USAGE, main
from vanthor.memory import Scope
from vanthor.memory.sqlite import LATEST_VERSION, MIGRATIONS
from vanthor.memory.sqlite_agents import SQLiteAgentStore
from vanthor.security.secrets import RESERVED_VARIABLES

SCOPE = Scope(user_id="local", workspace_id="personal")
SUM = "Calculate 25 multiplied by 17"
ANSWER = "425"


def cli(*argv: str, stdin: io.StringIO | None = None):
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), stdout=out, stderr=err, stdin=stdin or io.StringIO())
    return code, out.getvalue(), err.getvalue()


def tty(*argv: str, answer: str):
    """The command on a terminal, with ``answer`` typed at its question."""
    out, err = io.StringIO(), Tty()
    code = main(list(argv), stdout=out, stderr=err, stdin=Tty(answer))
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
    return path


@pytest.fixture
def later(monkeypatch):
    """A prune that counts back from a hundred days from now: everything
    that has ended by the time it is called is a hundred days old to it."""

    def move(days: float = 100) -> None:
        monkeypatch.setattr(prune_cli, "now", lambda: datetime.now(UTC) + timedelta(days=days))

    move()
    return move


def prices(tmp_path: Path, monkeypatch, *, model: str = "mock-arithmetic-1") -> None:
    """One unit per token, so that a run's cost is its tokens."""
    entry = {
        "provider": "mock",
        "model": model,
        "input_per_million": "1000000",
        "output_per_million": "1000000",
    }
    path = tmp_path / "prices.json"
    path.write_text(json.dumps({"currency": "USD", "prices": [entry]}), encoding="utf-8")
    monkeypatch.setenv("VANTHOR_PRICE_TABLE", str(path))


def create(agent: str = "reporter", *options: str) -> None:
    ok("agents", "create", agent, "--tool", "calculator", "--yes", *options)


def enqueue(agent: str = "reporter", *options: str) -> str:
    return str(shown("agents", "enqueue", agent, SUM, *options)["id"])


def run_due(*options: str) -> tuple[int, dict, str]:
    code, out, err = cli("agents", "run-due", "--json", "--quiet", *options)
    return code, json.loads(out), err


def done(agent: str = "reporter", *options: str) -> str:
    """A task of ``agent`` that ran and completed."""
    task = enqueue(agent, *options)
    code, summary, err = run_due("--agent", agent)
    assert code == EXIT_OK, (summary, err)
    return task


def log_events(task: str) -> list[dict]:
    """Every stored event of a task's runs."""
    return [event for run in shown("agents", "log", task)["runs"] for event in run["events"]]


def tasks() -> list[dict]:
    return shown("agents", "tasks")["tasks"]


def audit() -> list[dict]:
    return shown("audit", "list", "--limit", "200")["records"]


def raw(db: Path, sql: str, *values: object) -> list[tuple]:
    connection = sqlite3.connect(db)
    try:
        return connection.execute(sql, values).fetchall()
    finally:
        connection.close()


# ================================================================ prune: looking
def test_a_prune_needs_an_age_and_says_so(db):
    create()
    for argv, said in (
        (("agents", "prune"), "There is no default age"),
        (("agents", "prune", "--older-than", "90"), "whole number of hours or days"),
        (("agents", "prune", "--older-than", "30m"), "whole number of hours or days"),
        (("agents", "prune", "--older-than", "0d"), "whole number of hours or days"),
        (("agents", "prune", "--events-older-than", "week"), "whole number of hours or days"),
        (("agents", "prune", "--older-than", "1d", "--yes"), "--apply was not given"),
        (("agents", "prune", "--older-than", "1d", "--agent", "not an id"), "ID of an agent"),
    ):
        code, out, err = cli(*argv)
        assert code == EXIT_USAGE and said in err and out == "", argv
    code, _out, err = cli("agents", "prune", "--older-than", "1d", "--agent", "nobody")
    assert code == EXIT_EXECUTION_FAILED and "there is no agent nobody" in err


def test_a_prune_with_no_database_creates_none(db):
    out = ok("agents", "prune", "--older-than", "1d", "--apply", "--yes")
    assert "Nothing to remove: there are no tasks." in out
    assert not db.exists() and not db.parent.exists()
    assert shown("agents", "prune", "--older-than", "1d")["applied"] is False


def test_a_prune_only_looks_unless_it_is_told_to_apply(db, later):
    create()
    task = done()
    before = (raw(db, "SELECT COUNT(*) FROM agent_run_events"), len(audit()))
    out = ok("agents", "prune", "--older-than", "90d")
    assert "Would remove 1 task(s) that ended before" in out and "(1 completed)" in out
    assert "with 1 run(s)" in out and "stored events:" in out
    assert "never touched:  the audit log, the usage ledger" in out
    assert "Nothing was removed. Add --apply to remove this." in out
    look = shown("agents", "prune", "--older-than", "90d")
    assert look["applied"] is False and (look["tasks"], look["runs"]) == (1, 1)
    assert look["by_status"] == {"completed": 1} and look["events"] > 0
    assert look["events_before"] is None and look["agent"] is None
    # Nothing changed, and nothing was recorded: a look is not an event.
    assert shown("agents", "task", task)["status"] == "completed"
    assert (raw(db, "SELECT COUNT(*) FROM agent_run_events"), len(audit())) == before


def test_what_is_not_old_enough_stays(db, later):
    create()
    task = done()
    # The task ended a hundred days before the prune's moment.
    out = ok("agents", "prune", "--older-than", "101d", "--apply", "--yes")
    assert "Nothing to remove." in out
    later(days=0.5)
    assert shown("agents", "prune", "--older-than", "1d")["tasks"] == 0
    assert shown("agents", "prune", "--older-than", "11h")["tasks"] == 1
    assert shown("agents", "task", task)["status"] == "completed"


# ================================================================ prune: removing
def test_removing_is_confirmed_by_a_person(db, later):
    create()
    task = done()
    argv = ("agents", "prune", "--older-than", "90d", "--apply")
    # No terminal and no --yes: nothing happens.
    code, out, err = cli(*argv)
    assert code == EXIT_EXECUTION_FAILED and out == ""
    assert "Would remove 1 task(s)" in err and "there is no terminal to ask on" in err
    # A person who says no.
    code, out, err = tty(*argv, answer="n\n")
    assert code == EXIT_EXECUTION_FAILED and "It can't be undone. [y/N]" in err
    assert "Nothing was removed (not confirmed)." in err
    assert shown("agents", "task", task)["status"] == "completed"
    assert "retention.pruned" not in [record["type"] for record in audit()]
    # A person who says yes.
    code, out, err = tty(*argv, answer="y\n")
    assert code == EXIT_OK, err
    assert "Removed 1 task(s) that ended before" in out and "keeps its size" in out
    (record,) = [r for r in audit() if r["type"] == "retention.pruned"]
    assert record["data"]["confirmation"] == "interactive" and record["data"]["tasks"] == 1
    assert record["actor"].startswith("os:")


def test_a_pruned_task_is_gone_from_every_view_and_stays_in_the_audit_log(db, later):
    create()
    create("other")
    task, kept = done(), done("other")
    log_rows = log_events(task)
    assert log_rows
    removed = shown("agents", "prune", "--older-than", "1d", "--agent", "reporter", "--apply",
                    "--yes")  # fmt: skip
    assert removed["applied"] is True and removed["agent"] == "reporter"
    assert (removed["tasks"], removed["runs"], removed["events"]) == (1, 1, len(log_rows))
    assert [entry["id"] for entry in tasks()] == [kept]
    assert [run["task"] for run in shown("agents", "history")["runs"]] == [kept]
    for argv in (("agents", "task", task), ("agents", "retry", task), ("agents", "log", task)):
        code, _out, err = cli(*argv)
        assert code == EXIT_EXECUTION_FAILED and f"there is no task {task}" in err, argv
    metrics = {m["agent"]: m for m in shown("agents", "metrics")["agents"]}
    assert metrics["reporter"]["runs"] == 0 and metrics["reporter"]["oldest_run_at"] is None
    assert metrics["other"]["runs"] == 1 and metrics["other"]["oldest_run_at"] is not None
    # The log still says the task was queued, claimed and finished, and now
    # that it was pruned. And the chain is whole.
    about = [r["type"] for r in audit() if r["data"].get("task") == task]
    assert about == ["task.enqueued", "task.claimed", "task.finished"]
    assert audit()[-1]["type"] == "retention.pruned"
    assert "form one chain" in ok("audit", "verify")
    # The answer is in no table any more.
    assert raw(db, "SELECT COUNT(*) FROM agent_tasks WHERE result LIKE ?", f"%{ANSWER}%") == [(1,)]


def test_a_queued_task_is_not_removed_and_still_runs(db, later):
    create()
    done()
    waiting = enqueue()
    removed = shown("agents", "prune", "--older-than", "1h", "--events-older-than", "1h",
                    "--apply", "--yes")  # fmt: skip
    assert removed["tasks"] == 1 and removed["by_status"] == {"completed": 1}
    assert [(entry["id"], entry["status"]) for entry in tasks()] == [(waiting, "queued")]
    code, summary, err = run_due()
    assert code == EXIT_OK, err
    assert [(entry["task"], entry["status"]) for entry in summary["tasks"]] == [
        (waiting, "completed")
    ]


def test_only_the_stored_events_can_be_removed(db, later):
    create()
    task = done()
    assert log_events(task)
    out = ok("agents", "prune", "--events-older-than", "7d", "--apply", "--yes")
    assert "task(s)" not in out
    assert "stored events of tasks that ended before" in out and "those tasks stay" in out
    # The task, its answer and its numbers are all there. Its log is not.
    kept = shown("agents", "task", task)
    assert kept["status"] == "completed" and ANSWER in kept["result"]
    assert shown("agents", "metrics")["agents"][0]["completed"] == 1
    assert log_events(task) == []
    record = audit()[-1]
    assert record["type"] == "retention.pruned"
    assert (record["data"]["tasks"], record["data"]["runs"]) == (0, 0)
    assert record["data"]["events"] > 0 and record["data"]["tasks_before"] is None


def test_a_pruned_key_is_still_taken_and_the_command_says_why(db, later):
    create()
    task = done("reporter", "--dedupe-key", "report:2026-11-26")
    look = ok("agents", "prune", "--older-than", "1d")
    assert "dedupe keys:    1 stay taken" in look
    assert shown("agents", "prune", "--older-than", "1d", "--apply", "--yes")["keys_kept"] == 1
    code, out, err = cli("agents", "enqueue", "reporter", SUM, "--dedupe-key", "report:2026-11-26")
    assert code == EXIT_EXECUTION_FAILED and out == ""
    assert task in err and "removed by `vanthor agents prune`" in err
    assert "A key is never free again" in err
    assert tasks() == []
    # Another key queues as it always did.
    assert enqueue("reporter", "--dedupe-key", "report:2026-11-27")


def test_a_prune_that_finds_nothing_writes_and_migrates_nothing(db, later, monkeypatch):
    # A database as slice 3 left it, with an agent and no task.
    with monkeypatch.context() as patch:
        patch.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:9])
        patch.setattr("vanthor.memory.sqlite.LATEST_VERSION", 9)
        patch.setattr("vanthor.memory.sqlite_agents.LATEST_VERSION", 9)
        create()
    assert raw(db, "PRAGMA user_version") == [(9,)]
    records = raw(db, "SELECT COUNT(*) FROM audit_log")
    for argv in (
        ("agents", "prune", "--older-than", "1d"),
        ("agents", "prune", "--older-than", "1d", "--apply", "--yes"),
        ("agents", "prune", "--older-than", "1d", "--apply"),
        ("agents", "prune", "--older-than", "1d", "--agent", "nobody"),
        ("agents", "prune", "--older-than", "nonsense", "--apply", "--yes"),
    ):
        cli(*argv)
        assert raw(db, "PRAGMA user_version") == [(9,)], argv
    assert raw(db, "SELECT COUNT(*) FROM audit_log") == records
    assert LATEST_VERSION == 10


def test_a_database_from_before_run_logs_is_named_and_left_alone(db, later, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:8])
        patch.setattr("vanthor.memory.sqlite.LATEST_VERSION", 8)
        SQLiteAgentStore(db)
    code, _out, err = cli("agents", "prune", "--older-than", "1d", "--apply", "--yes")
    assert code == EXIT_EXECUTION_FAILED
    assert "schema version 8" in err and "vanthor agents run-due" in err
    assert raw(db, "PRAGMA user_version") == [(8,)]


# ================================================================ trends
def test_metrics_by_day_and_by_week_show_each_agents_periods(db):
    create()
    create("idle")
    done()
    done()
    out = ok("agents", "metrics", "--by", "day")
    assert "reporter: by day (UTC), the last 7" in out and "idle: by day (UTC), the last 7" in out
    assert "100% completed" in out and "no runs" in out
    assert "Runs removed by `agents prune` are not counted" in out
    trend = shown("agents", "metrics", "--by", "day", "--agent", "reporter")
    assert trend["by"] == "day"
    (agent,) = trend["agents"]
    assert agent["agent"] == "reporter" and len(agent["periods"]) == 7
    # Whichever UTC day the two runs fell in (the test may run at midnight):
    # they are in the trend, and all of them completed.
    assert sum(period["runs"] for period in agent["periods"]) == 2
    assert sum(period["completed"] for period in agent["periods"]) == 2
    busy = [period for period in agent["periods"] if period["runs"]]
    assert all(period["success_rate"] == 1.0 for period in busy)
    assert all(
        datetime.fromisoformat(period["start"]).tzinfo is None and "tasks" not in period
        for period in agent["periods"]
    )
    weeks = shown("agents", "metrics", "--by", "week", "--periods", "2")
    assert [len(entry["periods"]) for entry in weeks["agents"]] == [2, 2]
    assert "by week from Monday (UTC), the last 2" in ok(
        "agents", "metrics", "--by", "week", "--periods", "2"
    )
    # The totals are as they were, and say how far back they go.
    total = shown("agents", "metrics", "--agent", "reporter")["agents"][0]
    assert total["runs"] == 2 and total["oldest_run_at"] is not None
    assert "oldest run:" in ok("agents", "metrics", "--agent", "reporter")


def test_a_trend_needs_a_sensible_number_of_periods(db):
    create()
    for argv, said in (
        (("agents", "metrics", "--periods", "3"), "--periods goes with --by"),
        (("agents", "metrics", "--by", "day", "--periods", "0"), "between 1 and 90"),
        (("agents", "metrics", "--by", "day", "--periods", "91"), "between 1 and 90"),
    ):
        code, _out, err = cli(*argv)
        assert code == EXIT_USAGE and said in err, argv
    code, _out, err = cli("agents", "metrics", "--by", "day", "--agent", "nobody")
    assert code == EXIT_EXECUTION_FAILED and "there is no agent nobody" in err


def test_a_trend_with_no_database_creates_none(db):
    assert shown("agents", "metrics", "--by", "day") == {"by": "day", "agents": []}
    assert "No agents for" in ok("agents", "metrics", "--by", "week")
    assert not db.exists()


# ================================================================ an agent's budget
def test_an_agents_budget_is_stored_shown_confirmed_and_recorded(db, tmp_path, monkeypatch):
    prices(tmp_path, monkeypatch)
    code, _out, err = cli(
        "agents", "create", "reporter", "--tool", "calculator", "--budget-day", "0.50",
        "--budget-month", "5", "--yes",
    )  # fmt: skip
    assert code == EXIT_OK, err
    # Said before the question, with everything else that is being confirmed.
    assert "all its runs:  at most 0.5 per UTC day and 5 per UTC month" in err
    agent = shown("agents", "show", "reporter")
    assert (agent["config"]["budget_day"], agent["config"]["budget_month"]) == ("0.50", "5")
    assert [(p["period"], p["amount"], p["spent"], p["available"]) for p in agent["budget"]] == [
        ("day", "0.5", "0", "0.5"),
        ("month", "5", "0", "5"),
    ]
    text = ok("agents", "show", "reporter")
    assert "0 of 0.5 USD spent, 0.5 left" in text and "0 of 5 USD spent, 5 left" in text
    created = audit()[-1]
    assert created["type"] == "agent.created"
    assert (created["data"]["budget_day"], created["data"]["budget_month"]) == ("0.5", "5")
    # Changing it is a change of the agent: asked, and recorded.
    code, _out, err = cli("agents", "update", "reporter", "--budget-day", "2")
    assert code == EXIT_EXECUTION_FAILED and "there is no terminal to ask on" in err
    ok("agents", "update", "reporter", "--budget-day", "2", "--yes")
    assert audit()[-1]["data"]["budget_day"] == "2"
    ok("agents", "update", "reporter", "--no-budget", "--yes")
    cleared = shown("agents", "show", "reporter")
    assert cleared["config"]["budget_day"] is None and cleared["budget"] == []
    assert audit()[-1]["data"]["budget_month"] is None
    assert "all its runs" not in ok("agents", "show", "reporter")


def test_a_budget_must_be_an_amount_and_points_out_missing_prices(db):
    for argv, said in (
        (("--budget-day", "lots"), "--budget-day must be a number"),
        (("--budget-month", "-1"), "not a configuration an agent can have"),
        (("--budget-month", "NaN"), "not a configuration an agent can have"),
    ):
        code, _out, err = cli("agents", "create", "reporter", "--yes", *argv)
        assert code == EXIT_USAGE and said in err, argv
    code, _out, err = cli("agents", "create", "reporter", "--budget-day", "1", "--yes")
    assert code == EXIT_OK and "note: a budget needs prices" in err
    code, _out, err = cli("agents", "update", "reporter", "--no-budget", "--budget-day", "1")
    assert code == EXIT_USAGE and "can't both be given" in err


def test_an_agent_is_held_to_its_own_budget_and_the_others_go_on(db, tmp_path, monkeypatch):
    prices(tmp_path, monkeypatch)
    create("reporter", "--budget-day", "100000")
    create("other")
    done()
    spent = shown("agents", "show", "reporter")["budget"][0]["spent"]
    assert float(spent) > 0
    # The workspace has no budget of its own: the ledger was opened for the
    # agent's, and the run was recorded under the agent's name.
    assert raw(db, "SELECT agent_id, status FROM usage_runs") == [("reporter", "settled")]
    assert raw(db, "SELECT COUNT(*) FROM workspace_budgets") == [(0,)]
    # Now the day's budget is exactly what was spent: nothing is left.
    ok("agents", "update", "reporter", "--budget-day", spent, "--yes")
    held, free = enqueue("reporter"), enqueue("other")
    claims = len([r for r in audit() if r["type"] == "task.claimed"])
    code, summary, _err = run_due()
    assert code == EXIT_EXECUTION_FAILED
    # The other agent's task ran. The agent's own was never claimed: it
    # waits, with its attempts and its hand-backs untouched.
    assert [(e["task"], e["status"]) for e in summary["tasks"]] == [(free, "completed")]
    (over,) = summary["over_budget"]
    assert over["agent"] == "reporter" and "has nothing left" in over["message"]
    assert any("was passed over and its tasks stay queued" in p for p in summary["problems"])
    waiting = shown("agents", "task", held)
    assert (waiting["status"], waiting["attempts"], waiting["hand_backs"]) == ("queued", 0, 0)
    assert len([r for r in audit() if r["type"] == "task.claimed"]) == claims + 1
    assert "0 left" in ok("agents", "show", "reporter")
    # A person raises the budget, and the task runs.
    ok("agents", "update", "reporter", "--budget-day", "100000", "--yes")
    code, summary, err = run_due()
    assert code == EXIT_OK, err
    assert [(e["task"], e["status"]) for e in summary["tasks"]] == [(held, "completed")]
    assert summary["over_budget"] == []


def test_the_reservation_decides_when_the_look_was_too_early(db, tmp_path, monkeypatch):
    """Two workers can both see room. The second one's reservation is
    refused under the lock: its task is handed back, not failed, and the
    start goes on with the other agents."""
    prices(tmp_path, monkeypatch)
    create("reporter", "--budget-day", "100000")
    create("other")
    done()
    spent = shown("agents", "show", "reporter")["budget"][0]["spent"]
    ok("agents", "update", "reporter", "--budget-day", spent, "--yes")
    held, free = enqueue("reporter"), enqueue("other")

    def without_the_look(parts, scope, agent):
        # As if this worker had looked a moment before another run of the
        # agent reserved what was left.
        if parts.spending is None:
            return parts
        return replace(parts, spending=parts.spending.for_agent(worker._allowance(agent)))

    monkeypatch.setattr(worker, "_for_agent", without_the_look)
    code, summary, _err = run_due()
    assert code == EXIT_EXECUTION_FAILED
    assert [(e["task"], e["error_code"], e["status"]) for e in summary["tasks"]] == [
        (held, "agent_budget", "queued"),
        (free, None, "completed"),
    ]
    assert [entry["agent"] for entry in summary["over_budget"]] == ["reporter"]
    # Handed back: no attempt was used, and it did not end the start.
    back = shown("agents", "task", held)
    assert (back["status"], back["attempts"], back["hand_backs"]) == ("queued", 0, 1)
    assert not any("nothing else was claimed" in problem for problem in summary["problems"])
    # No model was called for it: the ledger holds the one run that was paid.
    assert raw(db, "SELECT COUNT(*) FROM usage_runs WHERE agent_id = 'reporter'") == [(1,)]


def test_an_agent_with_a_budget_is_not_started_without_a_price(db, tmp_path, monkeypatch):
    prices(tmp_path, monkeypatch, model="some-other-model")
    create("reporter", "--budget-day", "1")
    create("other")
    held, free = enqueue("reporter"), enqueue("other")
    code, summary, _err = run_due()
    assert code == EXIT_EXECUTION_FAILED
    # A budget that can't be evaluated admits nothing: fail closed, and only
    # for the agent that has one.
    assert [(e["task"], e["status"]) for e in summary["tasks"]] == [(free, "completed")]
    (problem,) = summary["problems"]
    assert f"task {held} of agent reporter was not started" in problem
    assert "the agent has a spending budget, and there is no price for" in problem
    assert shown("agents", "task", held)["status"] == "queued"
    assert summary["over_budget"] == []


def test_an_agents_budget_only_narrows_the_workspaces(db, tmp_path, monkeypatch):
    prices(tmp_path, monkeypatch)
    create("reporter", "--budget-day", "100000")
    done()
    spent = shown("agents", "show", "reporter")["budget"][0]["spent"]
    # The workspace's own day is used up by that run. The agent has plenty.
    ok("budget", "set", "day", spent, "--yes")
    held = enqueue()
    code, summary, _err = run_due()
    assert code == EXIT_EXECUTION_FAILED
    assert [(e["task"], e["error_code"]) for e in summary["tasks"]] == [(held, "workspace_budget")]
    assert summary["over_budget"] == []
    assert any("nothing else was claimed" in problem for problem in summary["problems"])
