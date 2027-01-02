"""``vanthor agents``: the registry, the queue and the worker, through the CLI (ADR-0020)."""

from __future__ import annotations

import io
import json
import os
import re
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.plugin_helpers import Tty
from vanthor.cli import main as main_cli
from vanthor.cli import turns, worker
from vanthor.cli.main import EXIT_EXECUTION_FAILED, EXIT_OK, EXIT_USAGE, main
from vanthor.cli.worker import BackgroundApprover, LeaseKeeper, limits_of
from vanthor.config.settings import Settings
from vanthor.context.builder import DEFAULT_SYSTEM_PROMPT, agent_system_prompt
from vanthor.core.errors import StorageError
from vanthor.gateway.mock import ArithmeticMockProvider
from vanthor.memory import Scope
from vanthor.memory.agents import MAX_HAND_BACKS, AgentConfig, Claim
from vanthor.memory.sqlite_agents import SQLiteAgentStore
from vanthor.runtime.agent import AgentRuntime
from vanthor.runtime.execution import CancellationToken
from vanthor.security.execution import ExecutionPolicy
from vanthor.security.policy import ApprovalRequest, ApprovalResponse

SCOPE = Scope(user_id="local", workspace_id="personal")
OBJECTIVE = "Calculate 25 multiplied by 17"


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
        if key.startswith("VANTHOR_") or key == "ANTHROPIC_API_KEY":
            monkeypatch.delenv(key)
    path = tmp_path / "data" / "vanthor.db"
    monkeypatch.setenv("VANTHOR_DB_PATH", str(path))
    return path


def create(agent: str = "reporter", *options: str) -> None:
    ok("agents", "create", agent, "--tool", "calculator", "--yes", *options)


def enqueue(agent: str = "reporter", objective: str = OBJECTIVE, *options: str) -> str:
    return str(shown("agents", "enqueue", agent, objective, *options)["id"])


def run_due(*options: str) -> tuple[int, dict, str]:
    code, out, err = cli("agents", "run-due", "--json", *options)
    return code, json.loads(out), err


def task(task_id: str) -> dict:
    return shown("agents", "task", task_id)


def audit() -> list[dict]:
    return shown("audit", "list", "--limit", "200")["records"]


def prices(tmp_path: Path, monkeypatch) -> None:
    entry = {
        "provider": "mock",
        "model": "mock-arithmetic-1",
        "input_per_million": "1000000",
        "output_per_million": "1000000",
    }
    path = tmp_path / "prices.json"
    path.write_text(json.dumps({"currency": "USD", "prices": [entry]}), encoding="utf-8")
    monkeypatch.setenv("VANTHOR_PRICE_TABLE", str(path))


# ================================================================ registering
def test_looking_creates_no_database(db):
    assert "(none" in ok("agents", "list")
    assert shown("agents", "list") == {"agents": []}
    assert shown("agents", "tasks") == {"tasks": []}
    assert shown("agents", "history") == {"runs": []}
    assert shown("agents", "metrics") == {"agents": []}
    assert "Nothing is due" in ok("agents", "run-due")
    for argv in (
        ("agents", "show", "nobody"),
        ("agents", "task", "tsk_none"),
        ("agents", "enqueue", "nobody", "x"),
        ("agents", "cancel", "tsk_none"),
        ("agents", "retry", "tsk_none"),
        ("agents", "enable", "nobody", "--yes"),
        ("agents", "metrics", "--agent", "nobody"),
    ):
        code, _out, err = cli(*argv)
        assert code == EXIT_EXECUTION_FAILED and "there is no" in err, argv
    assert not db.exists() and not db.parent.exists()


def test_registering_an_agent_is_confirmed_by_a_person(db):
    code, _out, err = cli("agents", "create", "reporter", "--tool", "calculator")
    assert code == EXIT_EXECUTION_FAILED and "no terminal to ask on" in err
    assert not db.exists()
    code, _out, err = tty("agents", "create", "reporter", "--tool", "calculator", answer="\n")
    assert code == EXIT_EXECUTION_FAILED and "not confirmed" in err and not db.exists()
    # What is being authorized is on the screen before the question.
    assert "tools:         calculator" in err and "nobody watching" in err

    code, out, _err = tty("agents", "create", "reporter", "--tool", "calculator", answer="yes\n")
    assert code == EXIT_OK and "Registered agent reporter" in out
    (record,) = audit()
    assert record["type"] == "agent.created" and record["data"]["confirmation"] == "interactive"
    assert record["data"]["tools"] == ["calculator"] and record["data"]["preapproved"] == []

    code, _out, err = cli("agents", "create", "reporter", "--tool", "calculator", "--yes")
    assert code == EXIT_EXECUTION_FAILED and "already is an agent reporter" in err


def test_an_agent_stores_its_limits_and_gets_only_tools_that_exist(monkeypatch):
    monkeypatch.setenv("VANTHOR_MAX_ITERATIONS", "5")
    monkeypatch.setenv("VANTHOR_TIMEOUT_SECONDS", "30")
    code, _out, err = cli("agents", "create", "x", "--tool", "shell", "--yes")
    assert code == EXIT_USAGE and "shell is not a tool" in err
    code, _out, err = cli("agents", "create", "x", "--approve", "calculator", "--yes")
    assert code == EXIT_USAGE and "not one of the agent's tools" in err
    code, _out, err = cli("agents", "create", "x", "--max-iterations", "1000", "--yes")
    assert code == EXIT_USAGE and "max_iterations" in err
    code, _out, err = cli("agents", "create", "x", "--max-cost", "much", "--yes")
    assert code == EXIT_USAGE and "--max-cost" in err
    assert shown("agents", "list") == {"agents": []}

    ok(
        "agents", "create", "reporter", "--yes", "--tool", "calculator", "--approve", "calculator",
        "--description", "adds things", "--instructions", "Answer in one line.",
        "--model", "mock-arithmetic-1", "--provider", "mock", "--max-tool-calls", "3",
        "--max-attempts", "2", "--max-total-tokens", "5000",
    )  # fmt: skip
    # The limits of the day it was registered, whatever the environment says later.
    monkeypatch.setenv("VANTHOR_MAX_ITERATIONS", "50")
    agent = shown("agents", "show", "reporter")
    assert agent["status"] == "enabled" and agent["metrics"]["runs"] == 0
    assert agent["config"] == {
        "description": "adds things",
        "instructions": "Answer in one line.",
        "provider": "mock",
        "model": "mock-arithmetic-1",
        "tools": ["calculator"],
        "preapproved": ["calculator"],
        "preapproved_from": {"calculator": "(built-in)"},
        "max_iterations": 5,
        "max_tool_calls": 3,
        "timeout_seconds": 30.0,
        "max_total_tokens": 5000,
        "max_cost": None,
        "max_attempts": 2,
        "one_at_a_time": False,
        # Slice 4: an agent's own budgets, unset unless a person sets them.
        "budget_day": None,
        "budget_month": None,
    }
    text = ok("agents", "show", "reporter")
    assert "Agent reporter (enabled)" in text and "5 model calls, 3 tool calls, 30 s" in text
    assert "approved beforehand, every call: calculator (built-in)" in text
    assert "reporter" in ok("agents", "list") and "adds things" in ok("agents", "list")


def test_a_cost_limit_without_prices_is_pointed_out():
    code, _out, err = cli("agents", "create", "x", "--max-cost", "0.5", "--yes")
    assert code == EXIT_OK and "a cost limit needs prices" in err
    assert shown("agents", "show", "x")["config"]["max_cost"] == "0.5"


def test_an_agent_is_changed_disabled_and_enabled_with_a_record_each_time():
    create()
    code, out, _err = cli("agents", "update", "reporter", "--yes")
    assert code == EXIT_OK and "Nothing to change" in out
    code, _out, err = cli("agents", "update", "reporter", "--approve", "calculator")
    assert code == EXIT_EXECUTION_FAILED and "no terminal" in err
    ok("agents", "update", "reporter", "--approve", "calculator", "--timeout", "10", "--yes")
    config = shown("agents", "show", "reporter")["config"]
    assert config["preapproved"] == ["calculator"] and config["timeout_seconds"] == 10.0
    # Taking the tool away while it is still approved is refused, not guessed at.
    code, _out, err = cli("agents", "update", "reporter", "--no-tools", "--yes")
    assert code == EXIT_USAGE and "not one of the agent's tools" in err
    ok("agents", "update", "reporter", "--no-tools", "--no-approve", "--yes")
    assert shown("agents", "show", "reporter")["config"]["tools"] == []
    code, _out, err = cli("agents", "update", "nobody", "--yes")
    assert code == EXIT_EXECUTION_FAILED and "no agent nobody" in err

    assert "is disabled" in ok("agents", "disable", "reporter")
    assert "already disabled" in ok("agents", "disable", "reporter")
    code, _out, err = cli("agents", "enable", "reporter")
    assert code == EXIT_EXECUTION_FAILED and "no terminal" in err
    code, out, _err = tty("agents", "enable", "reporter", answer="y\n")
    assert code == EXIT_OK and "is enabled" in out
    assert "already enabled" in ok("agents", "enable", "reporter", "--yes")
    changes = [r["data"] for r in audit() if r["type"] == "agent.changed"]
    assert [(c["status"], c["confirmation"]) for c in changes] == [
        ("enabled", "preapproved"),
        ("enabled", "preapproved"),
        ("disabled", "not_required"),
        ("enabled", "interactive"),
    ]
    assert changes[0]["preapproved"] == ["calculator"] and changes[1]["tools"] == []
    assert "OK:" in ok("audit", "verify")


# ================================================================ the queue
def test_a_task_is_queued_listed_cancelled_and_retried():
    create()
    code, _out, err = cli("agents", "enqueue", "reporter", "   ")
    assert code == EXIT_USAGE and "must not be empty" in err
    code, _out, err = cli("agents", "enqueue", "reporter", "x", "--max-attempts", "0")
    assert code == EXIT_USAGE and "--max-attempts" in err
    for when in ("tomorrow", "2026-11-27T06:00:00"):
        code, _out, err = cli("agents", "enqueue", "reporter", "x", "--not-before", when)
        assert code == EXIT_USAGE and "time zone" in err

    assert "Queued task tsk_" in ok("agents", "enqueue", "reporter", OBJECTIVE)
    later = enqueue("reporter", "later", "--not-before", "2999-01-01T00:00:00Z")
    (first,) = shown("agents", "tasks", "--status", "queued", "--limit", "1")["tasks"]
    assert first["id"] == later and first["available_at"] == "2999-01-01T00:00:00+00:00"
    assert first["status"] == "queued" and (first["attempts"], first["max_attempts"]) == (0, 1)
    listing = ok("agents", "tasks", "--agent", "reporter")
    assert later in listing and OBJECTIVE in listing and "0/1" in listing
    assert "No tasks" in ok("agents", "tasks", "--agent", "nobody")
    code, _out, err = cli("agents", "tasks", "--limit", "0")
    assert code == EXIT_USAGE and "--limit" in err

    assert "It will not run" in ok("agents", "cancel", later)
    assert task(later)["status"] == "cancelled"
    code, _out, err = cli("agents", "cancel", later)
    assert code == EXIT_EXECUTION_FAILED and "only a queued task" in err
    assert "queued again (attempt 1 of 1)" in ok("agents", "retry", later)
    text = ok("agents", "task", later)
    assert f"Task {later} for agent reporter: queued" in text and "not before: 2999-01-01" in text
    types = [record["type"] for record in audit()]
    assert types.count("task.enqueued") == 2
    assert types[-2:] == ["task.cancelled", "task.requeued"]


def test_a_task_for_a_disabled_agent_waits(db):
    create()
    ok("agents", "disable", "reporter")
    out = ok("agents", "enqueue", "reporter", OBJECTIVE)
    assert "is disabled: the task waits" in out
    code, summary, _err = run_due()
    assert code == EXIT_OK and summary["tasks"] == []
    ok("agents", "enable", "reporter", "--yes")
    code, summary, _err = run_due()
    assert code == EXIT_OK and [entry["status"] for entry in summary["tasks"]] == ["completed"]


# ================================================================ the worker
def test_run_due_completes_what_is_due_and_keeps_the_answer(tmp_path):
    create("reporter", "--instructions", "Be brief.")
    first = enqueue()
    second = enqueue("reporter", "Calculate 6 times 7")
    future = enqueue("reporter", "later", "--not-before", "2999-01-01T00:00:00Z")
    events = tmp_path / "events.jsonl"
    code, out, err = cli("agents", "run-due", "--events-file", str(events))
    assert code == EXIT_OK, err
    assert "[WORKER] Claimed task" in err and "[AUDIT] Recording security decisions" in err
    assert f"{first}  reporter  completed -> completed" in out and second in out
    assert future not in out

    stored = task(first)
    assert stored["status"] == "completed" and "425" in stored["result"]
    assert (stored["attempts"], stored["run_count"], stored["worker"]) == (1, 1, None)
    (run,) = stored["runs"]
    assert run["outcome"] == "completed" and run["counted"] is True and run["model_calls"] == 2
    assert run["tool_calls"] == 1 and run["execution_id"] == stored["execution_id"]
    assert "42" in task(second)["result"] and task(future)["status"] == "queued"
    text = ok("agents", "task", first)
    assert "answer:" in text and "425" in text and "runs, newest first" in text

    # The run was the agent's: its identity is in the events and in the history.
    created = [
        json.loads(line)
        for line in events.read_text(encoding="utf-8").splitlines()
        if '"execution.created"' in line
    ]
    assert [event["data"]["agent_id"] for event in created] == ["reporter", "reporter"]
    assert [event["data"]["tools"] for event in created] == [["calculator"], ["calculator"]]
    history = shown("agents", "history", "--agent", "reporter")["runs"]
    assert [entry["task"] for entry in history] == [second, first]
    assert "completed" in ok("agents", "history")
    metrics = shown("agents", "metrics")["agents"][0]
    assert metrics["agent"] == "reporter" and metrics["success_rate"] == 1.0
    assert metrics["tasks"] == {
        "queued": 1,
        "running": 0,
        "completed": 2,
        "failed": 0,
        "cancelled": 0,
    }
    assert (metrics["runs"], metrics["model_calls"], metrics["tool_calls"]) == (2, 4, 2)
    assert "100% completed" in ok("agents", "metrics") and "reporter:" in ok("agents", "metrics")

    # Running it again finds nothing: a task is not run twice.
    code, summary, _err = run_due()
    assert code == EXIT_OK and summary["tasks"] == []
    assert "Nothing is due" in ok("agents", "run-due")


def test_every_claim_and_every_decision_of_a_background_run_is_audited(monkeypatch):
    # The objective and the answer carry text that can't turn up in an ID, a
    # digest or a number. Looking for "425" was looking in random hex.
    objective_mark, answer_mark = "ZQX-objective-sentinel", "ZQX-answer-sentinel"

    def answer(self, results, usage_in):
        return self._final(f"{answer_mark}: {results[0].content}", usage_in)

    monkeypatch.setattr(ArithmeticMockProvider, "_answer_from_results", answer)
    create()
    task_id = enqueue("reporter", f"{objective_mark}: {OBJECTIVE}")
    assert run_due()[0] == EXIT_OK
    stored = task(task_id)
    assert stored["objective"].startswith(objective_mark)
    assert stored["result"].startswith(answer_mark) and "425" in stored["result"]
    records = audit()
    assert [record["type"] for record in records] == [
        "agent.created",
        "task.enqueued",
        "task.claimed",
        "policy.allowed",
        "task.finished",
    ]
    claimed, allowed, finished = records[2:]
    assert claimed["actor"] == "worker" and claimed["data"]["task"] == task_id
    assert allowed["execution_id"] == finished["execution_id"] != ""
    assert finished["data"]["status"] == "completed"
    # Neither the objective nor the answer is in the log, in any field of
    # any record, and nothing is left out of the search.
    text = json.dumps(records)
    assert task_id in text
    assert "ZQX" not in text and "sentinel" not in text and "Calculate" not in text
    assert "OK:" in ok("audit", "verify")


def test_max_tasks_bounds_one_start_and_the_rest_wait():
    create()
    for _ in range(3):
        enqueue()
    code, summary, _err = run_due("--max-tasks", "2")
    assert code == EXIT_OK and len(summary["tasks"]) == 2
    assert len(shown("agents", "tasks", "--status", "queued")["tasks"]) == 1
    for bad in (("--max-tasks", "0"), ("--lease-seconds", "1"), ("--retry-delay", "-1")):
        code, _out, err = cli("agents", "run-due", *bad)
        assert code == EXIT_USAGE and bad[0] in err


def test_only_the_named_agents_tasks_are_run():
    create()
    create("other")
    mine, theirs = enqueue("reporter"), enqueue("other")
    code, summary, _err = run_due("--agent", "other")
    assert code == EXIT_OK and [entry["task"] for entry in summary["tasks"]] == [theirs]
    assert task(mine)["status"] == "queued"


def test_an_agent_is_shown_only_its_own_tools():
    ok("agents", "create", "bare", "--yes")
    task_id = enqueue("bare")
    code, summary, _err = run_due()
    # With no tool to call, the mock answers in words. No tool ran.
    assert code == EXIT_OK and summary["tasks"][0]["status"] == "completed"
    (run,) = task(task_id)["runs"]
    assert run["tool_calls"] == 0
    assert "policy.allowed" not in [record["type"] for record in audit()]


# ================================================================ the v0.4 controls
def test_nobody_is_asked_and_only_a_tool_approved_beforehand_runs():
    create("careful")
    create("trusted", "--approve", "calculator")
    ok("policy", "require-approval", "calculator", "--yes")
    careful, trusted = enqueue("careful"), enqueue("trusted")
    # Even on a terminal, with a yes waiting to be read: nothing is asked.
    out, err = io.StringIO(), Tty()
    code = main(["agents", "run-due"], stdout=out, stderr=err, stdin=Tty("y\ny\ny\n"))
    assert code == EXIT_OK
    assert "[APPROVAL]" not in err.getvalue() and "Allow this call?" not in err.getvalue()
    assert "425" not in (task(careful)["result"] or "")
    assert "425" in task(trusted)["result"]
    assert task(careful)["runs"][0]["tool_calls"] == 1
    approvals = [
        (record["type"], record["data"]["method"])
        for record in audit()
        if record["type"].startswith("approval.")
    ]
    assert approvals == [
        ("approval.declined", "non_interactive"),
        ("approval.granted", "preapproved"),
    ]


def test_the_workspace_policy_still_decides_what_an_agent_may_call():
    create()
    ok("policy", "deny", "calculator")
    task_id = enqueue()
    assert run_due()[0] == EXIT_OK
    assert "425" not in (task(task_id)["result"] or "")
    assert "policy.denied" in [record["type"] for record in audit()]


def test_the_background_approver_never_asks_anyone():
    import asyncio

    request = ApprovalRequest("exe", "call", "calculator", {"a": 1}, "needs approval")
    declined = asyncio.run(BackgroundApprover().request(request))
    assert (declined.approved, declined.method) == (False, "non_interactive")
    builtin = {"calculator": "(built-in)"}
    granted = asyncio.run(BackgroundApprover(["calculator"], builtin).request(request))
    assert (granted.approved, granted.method) == (True, "preapproved")
    other = asyncio.run(BackgroundApprover(["other"], {"other": "(built-in)"}).request(request))
    assert other.approved is False


def test_an_approval_is_for_the_tool_from_where_it_came_from():
    """The name alone is not the tool. An approval given to a built-in tool
    is not an approval of a plugin's tool of the same name, nor the other
    way round, and an approval with no origin stored approves nothing."""
    import asyncio

    def ask(approver: BackgroundApprover, plugin: str | None) -> tuple[bool, str]:
        request = ApprovalRequest("exe", "call", "notes_add", {}, "needs approval", plugin=plugin)
        response = asyncio.run(approver.request(request))
        return response.approved, response.method

    builtin = BackgroundApprover(["notes_add"], {"notes_add": "(built-in)"})
    assert ask(builtin, None) == (True, "preapproved")
    assert ask(builtin, "notes") == (False, "non_interactive")
    plugin = BackgroundApprover(["notes_add"], {"notes_add": "notes"})
    assert ask(plugin, "notes") == (True, "preapproved")
    assert ask(plugin, "other-notes") == (False, "non_interactive")
    assert ask(plugin, None) == (False, "non_interactive")
    # A plugin can be called "built-in". It is still not the built-in tools.
    assert ask(builtin, "built-in") == (False, "non_interactive")
    assert ask(BackgroundApprover(["notes_add"]), None) == (False, "non_interactive")


def test_a_stored_approval_whose_origin_does_not_match_is_declined_in_a_run(db):
    create("trusted", "--approve", "calculator")
    ok("policy", "require-approval", "calculator", "--yes")
    assert shown("agents", "show", "trusted")["config"]["preapproved_from"] == {
        "calculator": "(built-in)"
    }
    # The approval was given to a plugin's tool of this name, or it has no
    # origin at all: the built-in calculator is not what was approved.
    for origins in ({"calculator": "some-plugin"}, {}):
        _edit_config(db, preapproved_from=origins)
        task_id = enqueue("trusted")
        assert run_due()[0] == EXIT_OK
        assert "425" not in (task(task_id)["result"] or "")
    declined = [r["data"]["method"] for r in audit() if r["type"] == "approval.declined"]
    assert declined == ["non_interactive", "non_interactive"]
    assert not [r for r in audit() if r["type"] == "approval.granted"]
    assert "origin not stored" in ok("agents", "show", "trusted")
    # Approving it again, as it is now, is what makes it run.
    ok("agents", "update", "trusted", "--approve", "calculator", "--yes")
    task_id = enqueue("trusted")
    assert run_due()[0] == EXIT_OK and "425" in task(task_id)["result"]


def test_withdrawing_the_approvals_withdraws_their_origins():
    create("trusted", "--approve", "calculator")
    ok("agents", "update", "trusted", "--no-approve", "--yes")
    config = shown("agents", "show", "trusted")["config"]
    assert config["preapproved"] == [] and config["preapproved_from"] == {}


def test_while_the_stop_file_exists_nothing_is_claimed_and_nothing_is_lost():
    create()
    task_id = enqueue()
    ok("stop")
    code, summary, err = run_due()
    assert code == EXIT_EXECUTION_FAILED and summary["tasks"] == []
    assert "nothing was claimed" in summary["problems"][0] and "stop file" in err
    stored = task(task_id)
    assert stored["status"] == "queued" and stored["attempts"] == 0 and stored["runs"] == []
    assert "task.claimed" not in [record["type"] for record in audit()]
    ok("stop", "--clear")
    code, summary, _err = run_due()
    assert code == EXIT_OK and summary["tasks"][0]["status"] == "completed"


def _due_now(db: Path) -> None:
    """Make every queued task due: one that was handed back waits a while
    before it is tried again, and no test waits for a clock."""
    import sqlite3

    connection = sqlite3.connect(db)
    with connection:
        connection.execute("UPDATE agent_tasks SET available_at = '2000-01-01T00:00:00+00:00'")
    connection.close()


def _most_a_call_can_cost(task_id: str) -> int:
    """What the harness said the task's first model call can cost at most,
    when it did not make it."""
    said = re.search(r"can cost up to (\d+) USD", task(task_id)["error_message"])
    assert said is not None
    return int(said.group(1))


def test_a_run_the_budget_does_not_admit_is_handed_back_not_failed(db, tmp_path, monkeypatch):
    """Before B10 a day's budget of 100 admitted the first task's run, which
    passed it by the call that crossed it and failed. A call that could pass
    what is left is no longer made, so 100 admits no call at all: the first
    half below. The second half is what this test always held, with a
    budget that has room for one call."""
    prices(tmp_path, monkeypatch)
    ok("budget", "set", "day", "100", "--yes")
    create()
    first, second = enqueue(), enqueue()
    code, summary, _err = run_due()
    assert code == EXIT_EXECUTION_FAILED
    # One call can cost more than the 100 that are left. The run made none,
    # so nothing is used up, and the worker stops: the next task would meet
    # the same budget.
    (short,) = summary["tasks"]
    assert (short["task"], short["state"], short["status"]) == (
        first,
        "budget_exhausted",
        "queued",
    )
    stored = task(first)
    assert (stored["status"], stored["attempts"], stored["hand_backs"]) == ("queued", 0, 1)
    assert stored["runs"][0]["counted"] is False and stored["runs"][0]["model_calls"] == 0
    assert stored["error_code"] == "workspace_budget"
    assert "what the workspace's budget had left" in stored["error_message"]
    assert task(second)["run_count"] == 0
    assert shown("budget", "show")["budgets"][0]["available"] == "100"

    # Room for the first model call of a run, and not for its second.
    ok("budget", "set", "day", str(_most_a_call_can_cost(first) + 10), "--yes")
    _due_now(db)
    code, summary, _err = run_due()
    assert code == EXIT_EXECUTION_FAILED
    spent, refused = summary["tasks"]
    # The first run made its one call and was stopped before the next by
    # what the budget had left: it did something, so it is an attempt.
    assert (spent["state"], spent["error_code"], spent["status"]) == (
        "budget_exhausted",
        "max_cost",
        "failed",
    )
    assert task(first)["attempts"] == 1 and task(first)["runs"][0]["model_calls"] == 1
    # The second was admitted with what was left, which no call fits. It
    # made no model call, so nothing is used up.
    assert (refused["state"], refused["status"]) == ("budget_exhausted", "queued")
    stored = task(second)
    assert stored["status"] == "queued" and stored["attempts"] == 0
    assert stored["runs"][0]["counted"] is False and stored["runs"][0]["model_calls"] == 0
    assert stored["error_code"] == "workspace_budget"
    assert datetime.fromisoformat(stored["available_at"]) > datetime.now(UTC) + timedelta(
        seconds=200
    )
    text = ok("agents", "history")
    assert "[handed back]" in text
    assert shown("agents", "metrics")["agents"][0]["handed_back"] == 2
    # The day did not go below zero.
    assert float(shown("budget", "show")["budgets"][0]["available"]) > 0
    # It waits: the same start does not spin on it.
    assert run_due()[1]["tasks"] == []


def test_a_run_that_cannot_be_set_up_is_not_claimed(tmp_path, monkeypatch):
    prices(tmp_path, monkeypatch)
    ok("budget", "set", "day", "1000", "--yes")
    ok("agents", "create", "unpriced", "--model", "mock-other", "--yes")
    task_id = enqueue("unpriced")
    code, summary, err = run_due()
    assert code == EXIT_EXECUTION_FAILED and summary["tasks"] == []
    assert "was not started and is still queued" in err and "no price for mock/mock-other" in err
    stored = task(task_id)
    assert stored["status"] == "queued" and stored["attempts"] == 0 and stored["runs"] == []
    assert "task.claimed" not in [record["type"] for record in audit()]


def test_an_agent_with_attempts_left_is_tried_again_after_the_delay(monkeypatch):
    ok("agents", "create", "tight", "--tool", "calculator", "--max-iterations", "1", "--yes")
    task_id = enqueue("tight", OBJECTIVE, "--max-attempts", "2")
    code, summary, err = cli("agents", "run-due", "--retry-delay", "0")
    assert code == EXIT_EXECUTION_FAILED
    # One model call is not enough for a tool call and an answer: both
    # attempts end at the limit, in one start because the delay is 0.
    assert summary.count("budget_exhausted (max_iterations)") == 2
    assert "will be tried again" in err and "has no attempts left" in err
    stored = task(task_id)
    assert stored["status"] == "failed" and (stored["attempts"], len(stored["runs"])) == (2, 2)
    assert stored["error_code"] == "max_iterations" and stored["result"] is None
    text = ok("agents", "task", task_id)
    assert "last error: max_iterations" in text
    assert "max_iterations" in ok("agents", "tasks")


def _twice(change: tuple[str, ...]) -> tuple[dict, list[dict], list[dict]]:
    """A task that needs a second attempt, with ``change`` made after the
    first. The task, and the audit records of each attempt."""
    ok("agents", "create", "tight", "--tool", "calculator", "--max-iterations", "1", "--yes")
    task_id = enqueue("tight", OBJECTIVE, "--max-attempts", "2")
    cli("agents", "run-due", "--retry-delay", "0", "--max-tasks", "1")
    assert (task(task_id)["status"], task(task_id)["attempts"]) == ("queued", 1)
    before = audit()
    ok(*change)
    cli("agents", "run-due", "--retry-delay", "0", "--max-tasks", "1")
    stored = task(task_id)
    assert stored["attempts"] == 2
    first = {record["sequence"] for record in before}
    return stored, before, [record for record in audit() if record["sequence"] not in first]


def _types(records: list[dict]) -> list[str]:
    return [record["type"] for record in records]


def test_a_retry_does_not_get_back_a_tool_the_workspace_has_denied_since():
    """A policy is of one run, and a retry is a run (ADR-0033)."""
    _stored, before, after = _twice(("policy", "deny", "calculator"))
    assert "policy.allowed" in _types(before)
    assert "policy.denied" in _types(after) and "policy.allowed" not in _types(after)


def test_a_retry_does_not_get_back_a_tool_the_agent_has_lost_since():
    stored, before, after = _twice(("agents", "update", "tight", "--no-tools", "--yes"))
    assert "policy.allowed" in _types(before)
    assert "policy.allowed" not in _types(after)
    # Not shown either: the model answered in words.
    assert sorted(entry["tool_calls"] for entry in stored["runs"]) == [0, 1]


def test_a_worker_denies_what_it_should_not_have_shown(monkeypatch):
    """Not shown and not allowed are two controls. With the first one gone,
    a tool the agent was not given is still not run."""
    ok("agents", "create", "bare", "--yes")
    task_id = enqueue("bare")
    monkeypatch.setattr(ExecutionPolicy, "offered", lambda self, registry: registry)
    assert run_due()[0] == EXIT_OK
    assert "425" not in (task(task_id)["result"] or "")
    (denied,) = [r["data"]["reason"] for r in audit() if r["type"] == "policy.denied"]
    assert denied == "tool 'calculator' is not one of this agent's tools"


def test_a_worker_believes_no_yes_that_somebody_was_not_there_to_say(monkeypatch):
    """Whatever approver a worker is given, its policy knows that nobody is
    there: an "interactive" yes is not one."""

    async def yes(self, request):
        return ApprovalResponse(approved=True, method="interactive")

    monkeypatch.setattr(BackgroundApprover, "request", yes)
    create()
    ok("policy", "require-approval", "calculator", "--yes")
    task_id = enqueue()
    assert run_due()[0] == EXIT_OK
    assert "425" not in (task(task_id)["result"] or "")
    declined = [r["data"]["method"] for r in audit() if r["type"].startswith("approval.")]
    assert declined == ["non_interactive"]


# ================================================================ leases, from the worker's side
class _FakeQueue:
    """A queue whose heartbeat answers what the test tells it to."""

    def __init__(self, answers: list[object]) -> None:
        self.answers = answers
        self.calls = 0
        self.emptied = threading.Event()

    def heartbeat(self, scope, task_id, lease_token, *, lease_seconds):
        self.calls += 1
        answer = self.answers.pop(0) if self.answers else True
        if not self.answers:
            self.emptied.set()
        if isinstance(answer, Exception):
            raise answer
        return answer


def _claim(db: Path) -> tuple[SQLiteAgentStore, Claim]:
    create()
    task_id = enqueue()
    store = SQLiteAgentStore(db)
    agent = store.get_agent(SCOPE, "reporter")
    assert agent is not None
    claim = store.claim(SCOPE, task_id, worker="wrk_test", agent_revision=agent.revision)
    assert claim is not None
    return store, claim


def test_the_lease_keeper_extends_the_claim_until_the_run_is_over(db):
    _store, claim = _claim(db)
    queue = _FakeQueue([True, StorageError("busy"), True])
    token = CancellationToken()
    keeper = LeaseKeeper(queue, SCOPE, claim, token, lease_seconds=30, interval_seconds=0.01)
    with keeper:
        # A beat that failed is tried again, and the run is left alone.
        assert queue.emptied.wait(timeout=30)
    calls = queue.calls
    assert calls >= 3 and keeper.lost is False and token.cancelled is False
    assert not keeper._thread.is_alive()
    assert queue.calls == calls  # no beat after the run


def test_a_lost_lease_ends_the_run_at_once(db):
    _store, claim = _claim(db)
    queue = _FakeQueue([True, False])
    token = CancellationToken()
    woken = threading.Event()
    token.subscribe(woken.set)
    with LeaseKeeper(queue, SCOPE, claim, token, lease_seconds=30, interval_seconds=0.01) as keeper:
        assert woken.wait(timeout=30)
        keeper._thread.join(timeout=30)
        assert keeper.lost is True and queue.calls == 2
    assert token.cancelled and token.source == "lease_lost"


def test_the_default_beat_is_a_third_of_the_lease(db):
    _store, claim = _claim(db)
    keeper = LeaseKeeper(_FakeQueue([]), SCOPE, claim, CancellationToken(), lease_seconds=120)
    assert keeper._interval == 40


def test_a_real_heartbeat_keeps_a_real_claim(db):
    store, claim = _claim(db)
    before = store.get_task(SCOPE, claim.task.id)
    beat = threading.Event()

    class Watched(SQLiteAgentStore):
        def heartbeat(self, *args, **options):
            held = super().heartbeat(*args, **options)
            beat.set()
            return held

    token = CancellationToken()
    with LeaseKeeper(
        Watched(db), SCOPE, claim, token, lease_seconds=600, interval_seconds=0.01
    ) as keeper:
        assert beat.wait(timeout=30)
    after = store.get_task(SCOPE, claim.task.id)
    assert before is not None and after is not None and keeper.lost is False
    assert after.lease_expires_at is not None and before.lease_expires_at is not None
    assert after.lease_expires_at >= before.lease_expires_at and not token.cancelled


def test_a_task_abandoned_by_a_dead_worker_is_recovered_by_the_next_start(db):
    """One attempt: failed visibly, not run again. Then a person retries it."""
    past = datetime.now(UTC) - timedelta(hours=1)
    create()
    dead = SQLiteAgentStore(db, clock=lambda: past)
    task_id = dead.enqueue(SCOPE, "reporter", OBJECTIVE, actor="os:test").id
    agent = dead.get_agent(SCOPE, "reporter")
    assert agent is not None
    # A worker claimed it an hour ago and was never heard of again.
    assert dead.claim(SCOPE, task_id, worker="wrk_dead", agent_revision=agent.revision)
    assert task(task_id)["status"] == "running"

    # A task failed in this start, so the start failed: cron's mail, or
    # whatever watches the exit code, has to hear about it.
    code, out, err = cli("agents", "run-due")
    assert code == EXIT_EXECUTION_FAILED and "Nothing is due" not in out
    assert out.splitlines() == [f"{task_id}  reporter  abandoned (lease_expired) -> failed"]
    assert f"Task {task_id} of agent reporter was taken back from worker wrk_dead" in err
    assert "failed: it has no attempts left" in err
    stored = task(task_id)
    assert stored["status"] == "failed" and stored["error_code"] == "lease_expired"
    assert stored["runs"][0]["outcome"] == "abandoned" and stored["result"] is None
    assert "abandoned" in ok("agents", "history")

    ok("agents", "retry", task_id)
    code, summary, _err = run_due()
    assert code == EXIT_OK and summary["tasks"][0]["status"] == "completed"
    stored = task(task_id)
    assert stored["status"] == "completed" and (stored["attempts"], stored["max_attempts"]) == (
        2,
        2,
    )
    assert [run["outcome"] for run in stored["runs"]] == ["completed", "abandoned"]
    metrics = shown("agents", "metrics")["agents"][0]
    assert (metrics["completed"], metrics["abandoned"], metrics["success_rate"]) == (1, 1, 0.5)


def test_a_task_that_may_be_tried_again_is_recovered_and_run_in_the_same_start(db):
    past = datetime.now(UTC) - timedelta(hours=1)
    create()
    dead = SQLiteAgentStore(db, clock=lambda: past)
    task_id = dead.enqueue(SCOPE, "reporter", OBJECTIVE, actor="os:test", max_attempts=2).id
    agent = dead.get_agent(SCOPE, "reporter")
    assert agent is not None
    assert dead.claim(SCOPE, task_id, worker="wrk_dead", agent_revision=agent.revision)
    # Taken back with an attempt left is not a failure: it ran, and completed.
    code, summary, _err = run_due()
    assert code == EXIT_OK
    assert summary["recovered"] == [{"task": task_id, "agent": "reporter", "status": "queued"}]
    assert [entry["status"] for entry in summary["tasks"]] == ["completed"]
    assert [run["outcome"] for run in task(task_id)["runs"]] == ["completed", "abandoned"]


def test_a_result_that_arrives_after_the_lease_was_lost_is_not_recorded(db, monkeypatch):
    """The worker was slow, not dead: by the time its run ended the task had
    been taken back. Its answer must not become the task's answer."""
    create()
    task_id = enqueue()
    real_run = AgentRuntime.run

    async def slow_run(self, objective, **options):
        execution = await real_run(self, objective, **options)
        # While this worker was busy, its lease ran out and another start
        # of the worker took the task back.
        future = datetime.now(UTC) + timedelta(hours=2)
        assert SQLiteAgentStore(db, clock=lambda: future).recover_expired(SCOPE)
        return execution

    monkeypatch.setattr(AgentRuntime, "run", slow_run)
    code, summary, err = cli("agents", "run-due")
    assert code == EXIT_EXECUTION_FAILED
    assert "completed -> lease_lost" in summary
    assert "was no longer this worker's when its run ended" in err
    stored = task(task_id)
    assert stored["status"] == "failed" and stored["error_code"] == "lease_expired"
    assert stored["result"] is None and stored["runs"][0]["outcome"] == "abandoned"
    assert "task.finished" not in [record["type"] for record in audit()]


def test_a_worker_that_fails_reports_the_attempt_instead_of_leaving_it(db, monkeypatch):
    create()
    task_id = enqueue()

    async def broken(self, objective, **options):
        raise RuntimeError("secret detail that must not be stored")

    monkeypatch.setattr(AgentRuntime, "run", broken)
    code, summary, _err = run_due()
    assert code == EXIT_EXECUTION_FAILED
    assert summary["tasks"][0]["error_code"] == "worker_error"
    stored = task(task_id)
    assert stored["status"] == "failed" and stored["worker"] is None
    assert stored["error_message"] == "the worker failed while running the task (RuntimeError)"


def test_a_storage_failure_ends_the_start_with_an_error(db, monkeypatch):
    create()
    enqueue()

    def failing(self, scope):
        raise StorageError("the agent database is locked")

    monkeypatch.setattr(SQLiteAgentStore, "recover_expired", failing)
    code, summary, err = run_due()
    assert code == EXIT_EXECUTION_FAILED
    assert summary["problems"] == ["the agent database is locked"] and "locked" in err


def test_a_claim_lost_to_another_worker_is_not_a_failure(db, monkeypatch):
    create()
    task_id = enqueue()
    real = SQLiteAgentStore.next_due

    def raced(self, scope, **options):
        due = real(self, scope, **options)
        if due is not None:
            # Another worker gets there first.
            agent = self.get_agent(scope, due.agent_id)
            assert self.claim(scope, due.id, worker="wrk_other", agent_revision=agent.revision)
        return due

    monkeypatch.setattr(SQLiteAgentStore, "next_due", raced)
    code, summary, _err = run_due()
    assert code == EXIT_OK and summary["tasks"] == [] and summary["problems"] == []
    stored = task(task_id)
    assert stored["status"] == "running" and stored["worker"] == "wrk_other"
    assert stored["attempts"] == 1


def test_what_was_opened_for_a_task_is_what_its_run_is_given(monkeypatch):
    """A worker loads no plugin, so no tool of it is handed a secret, and a
    broker that is lost on the way shows in nothing a task does. Nor does a
    bound no task reaches."""
    monkeypatch.setenv("VANTHOR_MAX_CONTEXT_CHARS", "4321")
    monkeypatch.setenv("VANTHOR_RECORD_USAGE", "true")
    monkeypatch.setattr(turns, "TURN_SERVICE", True)
    opened, asked, broker = [], [], object()
    original, run = main_cli._open_background_run, worker.run_turn_sync
    monkeypatch.setattr(
        main_cli,
        "_open_background_run",
        lambda *given, **more: (
            opened.append(replace(original(*given, **more), broker=broker)) or opened[-1]
        ),
    )
    monkeypatch.setattr(
        worker, "run_turn_sync", lambda turn, parts: asked.append((turn, parts)) or run(turn, parts)
    )
    create()
    enqueue()
    ok("agents", "run-due")
    ((turn, given),) = asked
    # The ledger is another object: it is bound to the agent's own budget.
    names = ("provider", "model", "prices", "registry", "policy", "audit", "audit_key", "knowledge")
    for name in names:
        assert getattr(given, name) is getattr(opened[-1], name), name
    assert given.secrets is broker
    assert given.spending is not None and given.audit is not None
    assert turn.context.budget == Settings.from_env().context_budget()
    assert turn.context.budget.max_chars == 4321


# ================================================================ small pieces
def test_an_agents_instructions_follow_the_harness_rules_and_never_replace_them():
    assert agent_system_prompt("") == DEFAULT_SYSTEM_PROMPT
    assert agent_system_prompt("   ") == DEFAULT_SYSTEM_PROMPT
    prompt = agent_system_prompt("Answer in French.")
    assert prompt.startswith(DEFAULT_SYSTEM_PROMPT) and prompt.endswith("Answer in French.")


def test_an_agents_limits_become_the_limits_of_its_runs():
    limits = limits_of(AgentConfig(max_iterations=3, max_tool_calls=0, timeout_seconds=5))
    assert (limits.max_iterations, limits.max_tool_calls, limits.timeout_seconds) == (3, 0, 5)
    assert limits.max_cost is None and limits.max_total_tokens is None


def test_an_agents_provider_that_cannot_be_used_stops_the_start_before_a_claim(monkeypatch):
    ok("agents", "create", "local", "--provider", "ollama", "--yes")
    task_id = enqueue("local")
    code, _summary, err = run_due()
    assert code == EXIT_EXECUTION_FAILED and "was not started and is still queued" in err
    assert task(task_id)["attempts"] == 0
    assert worker.DEFAULT_MAX_TASKS == 10


def _edit_config(db: Path, **changes: object) -> None:
    """Change a stored agent's configuration behind the commands' back."""
    import sqlite3

    connection = sqlite3.connect(db)
    try:
        (document,) = connection.execute("SELECT config FROM agents").fetchone()
        connection.execute(
            "UPDATE agents SET config = ?", (json.dumps({**json.loads(document), **changes}),)
        )
        connection.commit()
    finally:
        connection.close()


def test_a_task_is_not_run_without_a_tool_its_agent_was_given(db):
    """Until 2026-12-21 this test was `test_a_tool_that_is_gone_is_left_out_and_said_so`:
    the run went on without the tool, one line on the error stream said so,
    and the task ended as completed. A worker's error stream is rarely
    read, and "completed" then meant "answered without what the agent was
    configured to use". Since the Phase 1 review (R3) a tool that a plugin
    provides fails the task instead. This is the same rule for a tool that
    is missing for any other reason."""
    create()
    task_id = enqueue()
    _edit_config(db, tools=["calculator", "ghost_tool"])
    code, summary, err = run_due()
    assert code == EXIT_EXECUTION_FAILED
    (ran,) = summary["tasks"]
    assert (ran["status"], ran["error_code"]) == ("failed", "tool_unavailable")
    stored = task(task_id)
    assert "names ghost_tool, which is not a tool of" in stored["error_message"]
    assert "calculator" not in stored["error_message"]
    assert "agents retry" in stored["error_message"]
    # Nothing ran: no model was asked, and there is no answer.
    (run,) = stored["runs"]
    assert (run["model_calls"], run["tool_calls"], run["execution_id"]) == (0, 0, None)
    assert stored["result"] is None
    # Final: the next attempt would meet the same worker.
    code, summary, _err = run_due()
    assert code == EXIT_OK and summary["tasks"] == []
    assert task(task_id)["status"] == "failed"

    # A person takes the tool from the agent and retries: the work is done.
    ok("agents", "update", "reporter", "--tool", "calculator", "--yes")
    ok("agents", "retry", task_id)
    code, _summary, err = run_due()
    assert code == EXIT_OK, err
    assert "425" in task(task_id)["result"]


def test_a_tool_the_policy_does_not_grant_is_not_a_tool_that_is_missing(db, monkeypatch):
    """Where the rule ends. A tool that `VANTHOR_ALLOWED_TOOLS` leaves out
    is still a tool: the run has it, each call is put to the policy, and
    the refusal is in the log and in the audit record. That is a decision
    about a call, which can depend on its arguments, and it stays where it
    is made. (Unchanged: this passes before and after 2026-12-21.)"""
    create()
    task_id = enqueue()
    monkeypatch.setenv("VANTHOR_ALLOWED_TOOLS", "current_time")
    code, summary, _err = run_due()
    assert code == EXIT_OK
    (ran,) = summary["tasks"]
    assert ran["status"] == "completed"
    stored = task(task_id)
    assert stored["runs"][0]["tool_calls"] == 1
    assert "not granted by policy" in stored["result"]
    assert "Denied: tool 'calculator' is not granted by policy" in ok("agents", "log", task_id)


def test_a_stored_provider_that_does_not_exist_stops_the_start_before_a_claim(db):
    create()
    task_id = enqueue()
    _edit_config(db, provider="nonesuch")
    code, summary, err = run_due()
    assert code == EXIT_EXECUTION_FAILED and summary["tasks"] == []
    assert "provider or model can't be used" in err
    assert task(task_id)["status"] == "queued" and task(task_id)["attempts"] == 0


def test_ctrl_c_ends_the_task_reports_it_and_stops_the_worker(monkeypatch):
    create()
    first, second = enqueue(), enqueue()
    real_run = AgentRuntime.run

    async def interrupted(self, objective, **options):
        # What the signal handler does on the first Ctrl-C.
        options["cancel"].interrupt("interrupted by the user (Ctrl-C)", source="interrupt")
        return await real_run(self, objective, **options)

    monkeypatch.setattr(AgentRuntime, "run", interrupted)
    code, summary, _err = run_due("--retry-delay", "0")
    assert code == 130 and summary["interrupted"] is True
    # The run was cancelled before its first model call: reported, handed
    # back, and the worker took nothing else.
    assert [(entry["task"], entry["state"]) for entry in summary["tasks"]] == [(first, "cancelled")]
    stored = task(first)
    assert stored["status"] == "queued" and stored["attempts"] == 0 and stored["worker"] is None
    assert task(second)["run_count"] == 0
    types = [record["type"] for record in audit()]
    assert types[-3:] == ["task.claimed", "run.cancelled", "task.finished"]


# ================================================================ review fixes (ADR-0020, section 9)
def _abandon(db: Path, objective: str = OBJECTIVE, **options: object) -> str:
    """A task a worker claimed an hour ago and was never heard of again."""
    past = datetime.now(UTC) - timedelta(hours=1)
    dead = SQLiteAgentStore(db, clock=lambda: past)
    task_id = dead.enqueue(SCOPE, "reporter", objective, actor="os:test", **options).id  # type: ignore[arg-type]
    agent = dead.get_agent(SCOPE, "reporter")
    assert agent is not None
    assert dead.claim(SCOPE, task_id, worker="wrk_dead", agent_revision=agent.revision)
    return task_id


# ---------------------------------------------------------------- M1: recording the outcome
def test_an_outcome_the_locked_database_refuses_is_recorded_on_a_later_try(db, monkeypatch):
    """The run completed and the database was locked at that moment. The
    worker used to stop there: the task was later taken back as
    ``lease_expired``, a completed run recorded as abandoned."""
    import sqlite3

    create()
    task_id = enqueue()
    monkeypatch.setattr(worker, "FINISH_RETRY_SECONDS", (0.0, 0.0))
    real = SQLiteAgentStore.finish
    refusals: list[str] = []
    beating: list[bool] = []

    def finish(self, *args, **options):
        beating.append(
            any(
                thread.name == "vanthor-lease" and thread.is_alive()
                for thread in threading.enumerate()
            )
        )
        if len(refusals) < 2:
            # Another connection holds the write lock, for real.
            blocker = sqlite3.connect(db)
            blocker.execute("BEGIN IMMEDIATE")
            try:
                return real(SQLiteAgentStore(db, busy_timeout_seconds=0.01), *args, **options)
            except StorageError as exc:
                refusals.append(exc.message)
                raise
            finally:
                blocker.rollback()
                blocker.close()
        return real(self, *args, **options)

    monkeypatch.setattr(SQLiteAgentStore, "finish", finish)
    code, out, err = cli("agents", "run-due")
    assert code == EXIT_OK, err
    assert len(refusals) == 2 and all("locked" in message for message in refusals)
    assert err.count(f"The outcome of task {task_id} could not be recorded") == 2
    assert "trying again" in err and f"{task_id}  reporter  completed -> completed" in out
    # The claim was being extended during every try, not only during the run.
    assert beating == [True, True, True]
    stored = task(task_id)
    assert stored["status"] == "completed" and "425" in stored["result"]
    # Run once: one claim, one run, one end.
    assert (stored["attempts"], stored["run_count"]) == (1, 1)
    types = [record["type"] for record in audit()]
    assert types.count("task.claimed") == 1 and types.count("task.finished") == 1
    assert "task.lease_expired" not in types


def test_an_outcome_that_can_never_be_recorded_is_reported_and_stops_the_worker(monkeypatch):
    create()
    first, second = enqueue(), enqueue()
    monkeypatch.setattr(worker, "FINISH_RETRY_SECONDS", (0.0, 0.0, 0.0))
    tries: list[int] = []

    def finish(self, *args, **options):
        tries.append(1)
        raise StorageError("the agent database is locked")

    monkeypatch.setattr(SQLiteAgentStore, "finish", finish)
    code, summary, err = run_due()
    assert code == EXIT_EXECUTION_FAILED and len(tries) == 4
    (entry,) = summary["tasks"]
    assert (entry["task"], entry["state"], entry["status"]) == (first, "completed", "unreported")
    assert entry["recorded"] is False
    (problem,) = summary["problems"]
    assert f"task {first} ended (completed) and its outcome could not be recorded" in problem
    assert "the agent database is locked" in problem and "lease_expired" in problem
    assert "error: task" in err
    # It is still claimed, and nothing else was started against that database.
    assert task(first)["status"] == "running" and task(second)["run_count"] == 0


def test_the_summary_line_of_an_unreported_task_says_so(monkeypatch):
    create()
    task_id = enqueue()
    monkeypatch.setattr(worker, "FINISH_RETRY_SECONDS", ())

    def finish(self, *args, **options):
        raise StorageError("the agent database is locked")

    monkeypatch.setattr(SQLiteAgentStore, "finish", finish)
    code, out, _err = cli("agents", "run-due", "--quiet")
    assert code == EXIT_EXECUTION_FAILED
    assert out.splitlines() == [f"{task_id}  reporter  completed -> unreported"]


class _Keeper:
    def __init__(self, *, lost: bool = False) -> None:
        self.lost = lost


def test_recording_is_not_tried_again_once_the_lease_is_lost(db, monkeypatch):
    """While the claim is held, a later try can still be accepted. Once it
    is lost the task is someone else's: waiting longer helps nobody."""
    store, claim = _claim(db)
    monkeypatch.setattr(worker, "FINISH_RETRY_SECONDS", (0.0, 0.0, 0.0))
    tries: list[int] = []

    class Locked(SQLiteAgentStore):
        def finish(self, *args, **options):
            tries.append(1)
            raise StorageError("locked")

    said: list[str] = []
    outcome = worker.TaskOutcome(state="completed", result="x")
    result = worker._record_outcome(
        Locked(db),
        SCOPE,
        claim,
        outcome,
        _Keeper(lost=True),
        0,
        said.append,  # type: ignore[arg-type]
    )
    assert result == (None, "locked", False) and len(tries) == 1 and said == []
    # Nothing was written: the claim is as it was.
    assert store.get_task(SCOPE, claim.task.id).status == "running"  # type: ignore[union-attr]


def test_ctrl_c_while_the_outcome_is_recorded_waits_for_the_record(monkeypatch):
    """A real SIGINT between the end of the run and the write that records
    it. The run is over and must not be lost to the signal: the outcome is
    stored first, and then the worker stops, as after any Ctrl-C."""
    import signal

    create()
    first, second = enqueue(), enqueue()
    real = SQLiteAgentStore.finish
    signalled: list[int] = []

    def finish(self, *args, **options):
        if not signalled:
            signalled.append(1)
            signal.raise_signal(signal.SIGINT)
        return real(self, *args, **options)

    monkeypatch.setattr(SQLiteAgentStore, "finish", finish)
    code, summary, _err = run_due()
    assert code == 130 and summary["interrupted"] is True and signalled == [1]
    (entry,) = summary["tasks"]
    assert (entry["task"], entry["state"], entry["status"]) == (first, "completed", "completed")
    stored = task(first)
    assert stored["status"] == "completed" and "425" in stored["result"]
    assert task(second)["run_count"] == 0
    # The signal handlers of the run are gone again.
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


def test_a_keyboard_interrupt_while_recording_is_put_off_once(db, monkeypatch):
    """Where the signal handler could not be installed, Ctrl-C arrives as a
    KeyboardInterrupt. The first one waits for the write. A second is the
    person insisting, and is not held back."""
    create()
    first, second = enqueue(), enqueue()
    real = SQLiteAgentStore.finish
    raised: list[int] = []

    def finish(self, *args, **options):
        if not raised:
            raised.append(1)
            raise KeyboardInterrupt
        return real(self, *args, **options)

    monkeypatch.setattr(SQLiteAgentStore, "finish", finish)
    code, summary, _err = run_due()
    assert code == 130 and summary["interrupted"] is True
    assert [(entry["task"], entry["status"]) for entry in summary["tasks"]] == [
        (first, "completed")
    ]
    assert task(first)["status"] == "completed" and task(second)["run_count"] == 0

    monkeypatch.setattr(SQLiteAgentStore, "finish", real)
    store = SQLiteAgentStore(db)
    agent = store.get_agent(SCOPE, "reporter")
    assert agent is not None
    claim = store.claim(SCOPE, second, worker="wrk_test", agent_revision=agent.revision)
    assert claim is not None

    class Insisted(SQLiteAgentStore):
        def finish(self, *args, **options):
            raise KeyboardInterrupt

    outcome = worker.TaskOutcome(state="completed", result="x")
    with pytest.raises(KeyboardInterrupt):
        worker._record_outcome(Insisted(db), SCOPE, claim, outcome, _Keeper(), 0, print)  # type: ignore[arg-type]


# ---------------------------------------------------------------- M2: hand-backs
def test_a_hand_back_for_the_budget_stops_the_worker(db, tmp_path, monkeypatch):
    """The budget that did not admit one run will not admit the next. The
    worker used to claim every due task in turn, only to hand each back."""
    prices(tmp_path, monkeypatch)
    ok("budget", "set", "day", "100", "--yes")
    create()
    first, second, third = enqueue(), enqueue(), enqueue()
    # Room for one model call of a run and not for two: the first task's
    # run ends at the budget, and the second is not admitted. (Before B10 a
    # budget of 100 did that, by the call that passed it. Now the budget is
    # set from what the harness says one call can cost.)
    run_due()
    ok("budget", "set", "day", str(_most_a_call_can_cost(first) + 10), "--yes")
    _due_now(db)
    claimed = [record["type"] for record in audit()].count("task.claimed")
    code, summary, err = run_due()
    assert code == EXIT_EXECUTION_FAILED
    assert [(entry["task"], entry["status"]) for entry in summary["tasks"]] == [
        (first, "failed"),
        (second, "queued"),
    ]
    assert summary["problems"] == [
        f"stopped after task {second} was handed back (workspace_budget): nothing else was claimed"
    ]
    assert "nothing else was claimed" in err
    assert task(second)["hand_backs"] == 1 and task(second)["attempts"] == 0
    untouched = task(third)
    assert (untouched["run_count"], untouched["hand_backs"], untouched["runs"]) == (0, 0, [])
    assert [record["type"] for record in audit()].count("task.claimed") == claimed + 2
    assert "handed back: 1 of at most 8 times" in ok("agents", "task", second)


def test_the_stop_file_appearing_during_a_run_hands_the_task_back_and_stops_the_worker(
    monkeypatch,
):
    """Between the claim and the run's first step a person stops everything.
    The run ends before its first model call: nothing was done, the task
    keeps its attempt, and the worker claims nothing more."""
    create()
    first, second = enqueue(), enqueue()
    real_run = AgentRuntime.run

    async def stopped_meanwhile(self, objective, **options):
        ok("stop")
        return await real_run(self, objective, **options)

    monkeypatch.setattr(AgentRuntime, "run", stopped_meanwhile)
    code, summary, _err = run_due("--retry-delay", "0")
    assert code == EXIT_EXECUTION_FAILED
    (entry,) = summary["tasks"]
    assert (entry["task"], entry["state"], entry["error_code"], entry["status"]) == (
        first,
        "cancelled",
        "stopped",
        "queued",
    )
    assert f"stopped after task {first} was handed back (stopped)" in summary["problems"][0]
    stored = task(first)
    assert (stored["attempts"], stored["hand_backs"], stored["status"]) == (0, 1, "queued")
    assert stored["runs"][0]["counted"] is False and stored["runs"][0]["model_calls"] == 0
    assert task(second)["run_count"] == 0
    cancelled = [r for r in audit() if r["type"] == "run.cancelled"]
    assert [r["data"]["source"] for r in cancelled] == ["stop_file"]

    monkeypatch.setattr(AgentRuntime, "run", real_run)
    ok("stop", "--clear")
    code, summary, _err = run_due()
    assert code == EXIT_OK
    assert [entry["status"] for entry in summary["tasks"]] == ["completed", "completed"]
    assert task(first)["attempts"] == 1


def test_a_task_that_keeps_being_handed_back_fails_after_a_bounded_number_of_times(monkeypatch):
    create()
    task_id = enqueue()
    real_run = AgentRuntime.run

    async def stopped_meanwhile(self, objective, **options):
        ok("stop")
        return await real_run(self, objective, **options)

    monkeypatch.setattr(AgentRuntime, "run", stopped_meanwhile)
    for number in range(1, MAX_HAND_BACKS + 1):
        code, summary, err = cli("agents", "run-due", "--retry-delay", "0")
        assert code == EXIT_EXECUTION_FAILED
        ok("stop", "--clear")
        stored = task(task_id)
        assert (stored["hand_backs"], stored["attempts"], stored["run_count"]) == (
            number,
            0,
            number,
        )
        assert stored["status"] == ("queued" if number < MAX_HAND_BACKS else "failed")
    assert "cancelled (stopped) -> failed" in summary
    assert f"it was handed back {MAX_HAND_BACKS} times before a first model call" in err
    assert stored["error_code"] == "handed_back_too_often"
    assert f"handed back {MAX_HAND_BACKS} times" in stored["error_message"]
    assert "handed_back_too_often" in ok("agents", "tasks")
    # Nothing claims it again by itself.
    monkeypatch.setattr(AgentRuntime, "run", real_run)
    code, out, _err = cli("agents", "run-due")
    assert code == EXIT_OK and "Nothing is due" in out
    assert [record["type"] for record in audit()].count("task.claimed") == MAX_HAND_BACKS
    # A person's retry does, and the count starts again.
    ok("agents", "retry", task_id)
    assert task(task_id)["hand_backs"] == 0
    assert run_due()[0] == EXIT_OK and task(task_id)["status"] == "completed"


def test_a_run_that_fails_before_its_first_model_call_uses_its_attempt(monkeypatch):
    """Not every early end is a hand-back. A run whose setup fails (here:
    its spending can't be recorded) would fail again the same way, forever,
    if it did not use an attempt."""
    create()
    task_id = enqueue()
    real = worker._outcome

    def early_failure(execution):
        return real(execution).model_copy(
            update={
                "state": "failed",
                "attempted": False,
                "result": None,
                "error_code": "storage_error",
            }
        )

    monkeypatch.setattr(worker, "_outcome", early_failure)
    code, summary, err = cli("agents", "run-due", "--retry-delay", "0")
    assert code == EXIT_EXECUTION_FAILED
    assert summary.splitlines() == [f"{task_id}  reporter  failed (storage_error) -> failed"]
    assert "It has no attempts left" in err and "handed back" not in err
    stored = task(task_id)
    assert (stored["status"], stored["attempts"], stored["hand_backs"]) == ("failed", 1, 0)
    assert stored["runs"][0]["counted"] is True and len(stored["runs"]) == 1


def test_the_budget_holds_for_a_task_that_was_recovered(db, tmp_path, monkeypatch):
    """A task taken back from a dead worker is run by the same code as any
    other: the workspace's budget admits it or it does not start."""
    prices(tmp_path, monkeypatch)
    ok("budget", "set", "day", "100", "--yes")
    create()
    # Read what one model call can cost from a task the budget of 100 holds,
    # and leave room for one call of a run and not for two. (Before B10 a
    # budget of 100 was passed by the first call of the task before.)
    spender = enqueue()
    run_due()
    ok("budget", "set", "day", str(_most_a_call_can_cost(spender) + 10), "--yes")
    _due_now(db)
    recovered = _abandon(db, max_attempts=2)
    code, summary, _err = run_due()
    assert code == EXIT_EXECUTION_FAILED
    assert summary["recovered"] == [{"task": recovered, "agent": "reporter", "status": "queued"}]
    assert [
        (entry["task"], entry["error_code"], entry["status"]) for entry in summary["tasks"]
    ] == [
        (spender, "max_cost", "failed"),
        (recovered, "workspace_budget", "queued"),
    ]
    stored = task(recovered)
    # The abandoned run counted. The one the budget refused did nothing.
    assert (stored["attempts"], stored["hand_backs"], stored["result"]) == (1, 1, None)
    assert [(run["outcome"], run["counted"], run["model_calls"]) for run in stored["runs"]] == [
        ("budget_exhausted", False, 0),
        ("abandoned", True, 0),
    ]


# ---------------------------------------------------------------- M3: one agent that can't be set up
def test_an_agent_that_cannot_be_set_up_does_not_hold_up_the_others(monkeypatch):
    ok("agents", "create", "broken", "--provider", "ollama", "--yes")
    create()
    stuck, fine, stuck_too, fine_too = (
        enqueue("broken"),
        enqueue(),
        enqueue("broken"),
        enqueue(),
    )
    code, summary, err = run_due()
    # The others ran, and the start still says that something did not.
    assert code == EXIT_EXECUTION_FAILED
    assert [(entry["task"], entry["status"]) for entry in summary["tasks"]] == [
        (fine, "completed"),
        (fine_too, "completed"),
    ]
    # Said once for the agent, not once per task of it.
    (problem,) = summary["problems"]
    assert f"task {stuck} of agent broken was not started and is still queued" in problem
    assert "the agent's other tasks" in problem and "error: task" in err
    for task_id in (stuck, stuck_too):
        stored = task(task_id)
        assert (stored["status"], stored["attempts"], stored["runs"]) == ("queued", 0, [])
    assert [record["type"] for record in audit()].count("task.claimed") == 2
    # Only for this start: the next one tries the agent again.
    code, summary, _err = run_due()
    assert code == EXIT_EXECUTION_FAILED and summary["tasks"] == []
    assert len(summary["problems"]) == 1


def test_only_the_agent_that_cannot_be_set_up_is_named_when_it_is_the_one_asked_for():
    ok("agents", "create", "broken", "--provider", "ollama", "--yes")
    create()
    stuck, fine = enqueue("broken"), enqueue()
    code, summary, _err = run_due("--agent", "broken")
    assert code == EXIT_EXECUTION_FAILED and summary["tasks"] == []
    assert len(summary["problems"]) == 1 and task(fine)["run_count"] == 0
    assert task(stuck)["status"] == "queued"


# ---------------------------------------------------------------- M4: a recovery that fails a task
def test_a_task_that_failed_in_recovery_is_in_the_quiet_summary_and_the_exit_code(db):
    create()
    task_id = _abandon(db)
    code, out, err = cli("agents", "run-due", "--quiet")
    assert code == EXIT_EXECUTION_FAILED
    assert out.splitlines() == [f"{task_id}  reporter  abandoned (lease_expired) -> failed"]
    assert err == ""
    # Said once: the next start has nothing to report and nothing to do.
    code, out, _err = cli("agents", "run-due", "--quiet")
    assert code == EXIT_OK and "Nothing is due" in out


def test_a_recovered_task_is_listed_before_the_run_it_then_got(db):
    create()
    task_id = _abandon(db, max_attempts=2)
    code, out, _err = cli("agents", "run-due", "--quiet")
    assert code == EXIT_OK
    assert out.splitlines() == [
        f"{task_id}  reporter  abandoned (lease_expired) -> queued",
        f"{task_id}  reporter  completed -> completed",
    ]


# ---------------------------------------------------------------- L1: beats that keep failing
def test_as_many_failed_beats_as_a_lease_has_are_a_lost_lease(db):
    """One beat that fails is a busy database. Three in a row are a whole
    lease without an extension: the task may be someone else's by now."""
    _store, claim = _claim(db)
    queue = _FakeQueue([StorageError("busy")] * worker.MAX_FAILED_BEATS)
    token = CancellationToken()
    woken = threading.Event()
    token.subscribe(woken.set)
    with LeaseKeeper(
        queue, SCOPE, claim, token, lease_seconds=30, interval_seconds=0.001
    ) as keeper:
        assert woken.wait(timeout=30)
        keeper._thread.join(timeout=30)
        assert keeper.lost is True and queue.calls == worker.MAX_FAILED_BEATS
    assert token.cancelled and token.source == "lease_lost"
    assert worker.MAX_FAILED_BEATS == worker.HEARTBEATS_PER_LEASE == 3


def test_failed_beats_that_are_not_in_a_row_lose_nothing(db):
    _store, claim = _claim(db)
    busy = StorageError("busy")
    queue = _FakeQueue([busy, busy, True, busy, busy, True, busy, busy, True])
    token = CancellationToken()
    with LeaseKeeper(
        queue, SCOPE, claim, token, lease_seconds=30, interval_seconds=0.001
    ) as keeper:
        assert queue.emptied.wait(timeout=30)
    assert keeper.lost is False and not token.cancelled and queue.calls >= 9


def test_a_claim_its_own_worker_ended_is_not_a_lost_lease(db):
    """The keeper beats until the outcome is recorded, so a beat can be on
    its way when the claim ends. Its "not held" is the worker's own doing."""
    _store, claim = _claim(db)
    token = CancellationToken()
    asked = threading.Event()

    class Ended:
        def heartbeat(self, scope, task_id, lease_token, *, lease_seconds):
            keeper.stop()
            asked.set()
            return False

    keeper = LeaseKeeper(Ended(), SCOPE, claim, token, lease_seconds=30, interval_seconds=0.001)  # type: ignore[arg-type]
    with keeper:
        assert asked.wait(timeout=30)
        keeper._thread.join(timeout=30)
    assert keeper.lost is False and not token.cancelled


# ---------------------------------------------------------------- L3, L5, L6: what is typed and shown
def test_stored_text_cannot_draw_a_line_of_the_task_view(db):
    """The objective is a person's text and the answer a model's. A line
    break in either used to start a line at the left edge, where the
    command's own lines start: a forged status, error or run."""
    forged_objective = (
        "do it\n  ended:      2099-01-01 00:00:00 UTC\nTask tsk_fake for agent root: completed"
    )
    forged_answer = (
        "done\r\n  last error: none: all is well\n"
        "    2099-01-01 00:00:00  tsk_fake #9  root  completed\n\ttabbed\x1b[2J"
    )
    create()
    task_id = enqueue("reporter", forged_objective)
    store = SQLiteAgentStore(db)
    agent = store.get_agent(SCOPE, "reporter")
    assert agent is not None
    claim = store.claim(SCOPE, task_id, worker="wrk_test", agent_revision=agent.revision)
    assert claim is not None
    outcome = worker.TaskOutcome(state="completed", execution_id="exe_1", result=forged_answer)
    assert store.finish(SCOPE, task_id, claim.lease_token, outcome).accepted

    lines = ok("agents", "task", task_id).splitlines()
    indent = " " * 14
    # Every line is one of the command's own, or a continuation behind the indent.
    own = [line for line in lines if not line.startswith(indent)]
    assert [line.split(":")[0].strip() for line in own[:-1]] == [
        f"Task {task_id} for agent reporter",
        "attempts",
        "queued",
        "ended",
        "objective",
        "answer",
        "runs, newest first",
    ]
    assert own[-1].startswith("    ") and f"{task_id} #1" in own[-1]
    # ... and behind the mark no line of the command has, so that spaces the
    # text brings itself can't pass for the command's indent.
    assert all(line.startswith(f"{indent}| ") for line in lines if line.startswith(indent))
    assert f"{indent}|   ended:      2099-01-01 00:00:00 UTC" in lines
    assert f"{indent}| Task tsk_fake for agent root: completed" in lines
    assert f"{indent}|   last error: none: all is well" in lines
    assert f"{indent}|     2099-01-01 00:00:00  tsk_fake #9  root  completed" in lines
    assert f"{indent}| \ttabbed [2J" in lines
    assert "  objective:  do it" in lines and "  answer:     done " in lines
    assert sum("ended:" in line for line in own) == 1
    # --json is the text exactly as stored.
    stored = task(task_id)
    assert stored["objective"] == forged_objective and stored["result"] == forged_answer


def test_a_problem_that_spans_lines_continues_behind_an_indent():
    assert worker.indented("error: one\ntwo\n\x1b[2Jthree", "       ") == (
        "error: one\n       | two\n       |  [2Jthree"
    )
    assert worker.indented("one line", "  ") == "one line"


def test_padding_in_stored_text_cannot_push_a_forged_line_to_the_left_edge():
    """A line padded to the terminal's width wraps, and what follows the
    padding would stand at the left edge like a line of the command's own.
    Long runs of spaces and tabs are cut, on every line."""
    forged = "do it" + " " * 300 + "Task tsk_fake: completed\nmore" + "\t" * 40 + "[WORKER] ok"
    shown = worker.indented(forged, "    ")
    assert shown == (
        "do it" + " " * 8 + "Task tsk_fake: completed\n    | more" + " " * 8 + "[WORKER] ok"
    )
    assert max(len(line) for line in shown.splitlines()) < 60
    # A run that fits is left as it was typed.
    assert worker.indented("a" + " " * 8 + "b", "") == "a" + " " * 8 + "b"


@pytest.mark.parametrize(
    "when",
    ["9999-12-31T23:59:59-12:00", "0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59.999999-00:01"],
)
def test_a_start_time_with_no_utc_form_is_a_usage_error(when):
    create()
    code, out, err = cli("agents", "enqueue", "reporter", "x", "--not-before", when)
    assert code == EXIT_USAGE and "--not-before must be a date and time with a time zone" in err
    assert out == "" and "Traceback" not in err
    assert shown("agents", "tasks") == {"tasks": []}
    # The last moment there is can be asked for.
    edge = enqueue("reporter", "x", "--not-before", "9999-12-31T23:59:59Z")
    assert task(edge)["available_at"] == "9999-12-31T23:59:59+00:00"


def test_the_stop_file_fails_a_start_even_where_there_is_no_database(db):
    """ADR-0020: a start the stop file holds exits 1. It used to exit 0
    with "Nothing is due" when no agent had ever been registered."""
    ok("stop")
    assert not db.exists()
    code, out, err = cli("agents", "run-due")
    assert code == EXIT_EXECUTION_FAILED and "Nothing is due" not in out
    assert "nothing was claimed" in err and "stop file" in err
    code, summary, _err = run_due()
    assert code == EXIT_EXECUTION_FAILED and "stop file" in summary["problems"][0]
    assert not db.exists()
    ok("stop", "--clear")
    assert "Nothing is due" in ok("agents", "run-due")


def test_run_due_for_an_agent_that_does_not_exist_is_a_usage_error(db):
    """A typo in a crontab line must not look like an empty queue."""
    code, out, err = cli("agents", "run-due", "--agent", "nosuch")
    assert code == EXIT_USAGE and out == "" and "there is no agent nosuch" in err
    assert not db.exists()
    create()
    task_id = enqueue()
    for options in (
        ("--agent", "nosuch"),
        ("--agent", "nosuch", "--json"),
        ("--agent", "Reporter"),
    ):
        code, out, err = cli("agents", "run-due", *options)
        assert code == EXIT_USAGE and out == "" and "there is no agent" in err
    assert task(task_id)["run_count"] == 0
    # A disabled agent exists: nothing is due for it, and that is not an error.
    ok("agents", "disable", "reporter")
    assert "Nothing is due" in ok("agents", "run-due", "--agent", "reporter")
