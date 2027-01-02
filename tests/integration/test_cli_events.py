"""Events through the CLI: ``agents trigger``, what the worker says about a
trigger, and ``agents log`` (ADR-0020, slice 3).

Time is handed to these tests: the stores the commands open are given the
test's clock. Nothing here sleeps or waits.
"""

from __future__ import annotations

import io
import json
import os
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.plugin_helpers import Tty
from vanthor.cli import agents as agents_cli
from vanthor.cli import runlog as runlog_cli
from vanthor.cli import schedules as schedules_cli
from vanthor.cli import triggers as triggers_cli
from vanthor.cli import worker
from vanthor.cli.main import EXIT_EXECUTION_FAILED, EXIT_OK, EXIT_USAGE, main
from vanthor.core.errors import StorageError
from vanthor.memory import Scope
from vanthor.memory.agents import (
    MAX_CHAIN_DEPTH,
    MAX_CHAIN_TASKS,
    MAX_TRIGGERS_PER_SOURCE,
    TaskOutcome,
)
from vanthor.memory.sqlite import MIGRATIONS
from vanthor.memory.sqlite_agents import SQLiteAgentStore
from vanthor.memory.sqlite_runlog import SQLiteRunLog
from vanthor.memory.sqlite_schedules import SQLiteScheduleStore
from vanthor.memory.sqlite_triggers import SQLiteTriggerStore
from vanthor.security.secrets import REDACTED, RESERVED_VARIABLES, redactor

SCOPE = Scope(user_id="local", workspace_id="personal")
SUM = "Calculate 25 multiplied by 17"
FOLLOW_UP = "Calculate 3 plus 4"
START = datetime(2026, 11, 26, 12, 7, tzinfo=UTC)
# Letters only: can't be part of an ID, a digest or a number.
CANARY = "ZQXcanaryJKVsecretWYP"


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


def cli(*argv: str, stdin: io.StringIO | None = None):
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), stdout=out, stderr=err, stdin=stdin or io.StringIO())
    return code, out.getvalue(), err.getvalue()


def tty(*argv: str, answer: str):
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
    # And every credential of the harness, whatever its name: each is a value
    # a run removes from what it stores (the review's M2).
    for name in RESERVED_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "data" / "vanthor.db"
    monkeypatch.setenv("VANTHOR_DB_PATH", str(path))
    return path


@pytest.fixture(autouse=True)
def clock(monkeypatch) -> Clock:
    """Every store a command opens tells the time the test tells it."""
    clock = Clock()

    def agent_store(path: Path) -> SQLiteAgentStore:
        return SQLiteAgentStore(path, clock=clock)

    def schedule_store(path: Path) -> SQLiteScheduleStore:
        return SQLiteScheduleStore(path, clock=clock)

    def trigger_store(path: Path) -> SQLiteTriggerStore:
        return SQLiteTriggerStore(path, clock=clock)

    def agent_reader(path: Path) -> SQLiteAgentStore:
        return SQLiteAgentStore(path, clock=clock, read_only=True)

    def schedule_reader(path: Path) -> SQLiteScheduleStore:
        return SQLiteScheduleStore(path, clock=clock, read_only=True)

    def trigger_reader(path: Path) -> SQLiteTriggerStore:
        return SQLiteTriggerStore(path, clock=clock, read_only=True)

    for module in (worker, agents_cli):
        monkeypatch.setattr(module, "open_store", agent_store)
    for module in (worker, schedules_cli):
        monkeypatch.setattr(module, "open_schedule_store", schedule_store)
    monkeypatch.setattr(triggers_cli, "open_trigger_store", trigger_store)
    # The stores a command looks with (the review's M3) tell the same time.
    for module in (worker, agents_cli, schedules_cli, triggers_cli):
        monkeypatch.setattr(module, "read_store", agent_reader)
    for module in (worker, agents_cli, schedules_cli):
        monkeypatch.setattr(module, "read_schedule_store", schedule_reader)
    monkeypatch.setattr(triggers_cli, "read_trigger_store", trigger_reader)
    return clock


def create(*agents: str) -> None:
    for agent in agents:
        ok("agents", "create", agent, "--tool", "calculator", "--yes")


def trigger(name: str = "ab", source: str = "a", on: str = "completed", target: str = "b", *more):
    ok("agents", "trigger", "add", name, source, on, target, FOLLOW_UP, "--yes", *more)


def enqueue(agent: str = "a", objective: str = SUM) -> str:
    return shown("agents", "enqueue", agent, objective)["id"]


def run_due(*options: str) -> tuple[int, dict, str]:
    code, out, err = cli("agents", "run-due", "--json", *options)
    return code, json.loads(out), err


def tasks() -> list[dict]:
    return list(reversed(shown("agents", "tasks")["tasks"]))


def raw(db: Path, sql: str, *values: object) -> list[tuple]:
    connection = sqlite3.connect(db)
    try:
        rows = connection.execute(sql, values).fetchall()
        connection.commit()
        return rows
    finally:
        connection.close()


def audit() -> list[dict]:
    return shown("audit", "list", "--limit", "200")["records"]


def audit_types() -> list[str]:
    return [record["type"] for record in audit()]


# ================================================================ storing a trigger
def test_looking_at_triggers_creates_no_database(db):
    assert "(none" in ok("agents", "trigger", "list")
    assert shown("agents", "trigger", "list") == {"triggers": []}
    for argv in (
        ("agents", "trigger", "show", "ab"),
        ("agents", "trigger", "add", "ab", "a", "completed", "b", "x", "--yes"),
        ("agents", "trigger", "update", "ab", "--on", "any", "--yes"),
        ("agents", "trigger", "enable", "ab", "--yes"),
        ("agents", "trigger", "disable", "ab"),
    ):
        code, _out, err = cli(*argv)
        assert code == EXIT_EXECUTION_FAILED and "there is no" in err, argv
    assert not db.exists()


def test_looking_does_not_bring_an_older_database_up_to_date(db, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:8])
        patch.setattr("vanthor.memory.sqlite.LATEST_VERSION", 8)
        SQLiteScheduleStore(db)
    assert raw(db, "PRAGMA user_version") == [(8,)]
    assert shown("agents", "trigger", "list") == {"triggers": []}
    code, _out, err = cli("agents", "trigger", "show", "ab")
    assert code == EXIT_EXECUTION_FAILED and "no trigger ab" in err
    code, _out, err = cli("agents", "trigger", "disable", "ab")
    assert code == EXIT_EXECUTION_FAILED and "no trigger ab" in err
    assert raw(db, "PRAGMA user_version") == [(8,)]


def test_adding_a_trigger_shows_what_is_authorized_and_asks(db):
    create("a", "b")
    argv = ("agents", "trigger", "add", "ab", "a", "completed", "b", FOLLOW_UP)
    # No terminal and no --yes: nothing is stored.
    code, out, err = cli(*argv)
    assert code == EXIT_EXECUTION_FAILED and out == ""
    assert "there is no terminal to ask on: use --yes" in err
    # On a terminal, the answer has to be yes.
    code, out, err = tty(*argv, answer="n\n")
    assert code == EXIT_EXECUTION_FAILED and "Nothing was changed (not confirmed)" in err
    assert shown("agents", "trigger", "list") == {"triggers": []}
    assert "trigger.created" not in audit_types()
    code, out, err = tty(*argv, "--max-attempts", "2", answer="y\n")
    assert code == EXIT_OK, err
    assert "Stored trigger ab: a (completed) -> b." in out
    # What was on the screen before the question.
    for piece in (
        "Trigger ab",
        "when:           a task of agent a ends as completed",
        "then:           one task is queued for agent b",
        "its agent:      b (enabled); tools: calculator",
        "each task:      at most 2 attempt(s)",
        f"at most {MAX_CHAIN_DEPTH} follow-ups deep and {MAX_CHAIN_TASKS} tasks in all",
        "passed on:      nothing",
        f"objective:      {FOLLOW_UP}",
        "with nobody watching",
    ):
        assert piece in err, piece
    record = audit()[-1]
    assert record["type"] == "trigger.created" and record["data"]["confirmation"] == "interactive"
    assert record["data"]["trigger"] == "ab" and record["data"]["agent"] == "b"
    # Keyed with the audit key of this database, and never the text.
    assert len(record["data"]["objective_hmac_sha256"]) == 64
    assert FOLLOW_UP not in json.dumps(audit())
    assert shown("audit", "verify")["ok"] is True


def test_what_is_typed_wrong_is_a_usage_error_and_nothing_is_shown(db):
    create("a", "b")
    for argv in (
        ("agents", "trigger", "add", "no spaces", "a", "completed", "b", "x", "--yes"),
        ("agents", "trigger", "add", "ab", "a", "completed", "b", "  ", "--yes"),
        ("agents", "trigger", "add", "ab", "a", "completed", "a", "x", "--yes"),
        ("agents", "trigger", "add", "ab", "a", "completed", "b", "x", "--max-attempts", "0"),
    ):
        code, out, err = cli(*argv)
        assert code == EXIT_USAGE and out == "" and err.startswith("error: "), argv
        assert "Trigger " not in err
    with pytest.raises(SystemExit) as wrong:
        cli("agents", "trigger", "add", "ab", "a", "sometimes", "b", "x", "--yes")
    assert wrong.value.code == EXIT_USAGE
    code, _out, err = cli(
        "agents", "trigger", "add", "ab", "a", "completed", "nobody", "x", "--yes"
    )
    assert code == EXIT_EXECUTION_FAILED and "no agent nobody" in err
    assert shown("agents", "trigger", "list") == {"triggers": []}


def test_a_trigger_id_is_not_stored_twice_and_an_agent_has_only_so_many(db):
    create("a", "b")
    trigger()
    code, _out, err = cli("agents", "trigger", "add", "ab", "a", "failed", "b", "x", "--yes")
    assert code == EXIT_EXECUTION_FAILED and "already is a trigger ab" in err
    for number in range(MAX_TRIGGERS_PER_SOURCE - 1):
        trigger(f"t{number}")
    code, _out, err = cli("agents", "trigger", "add", "more", "a", "failed", "b", "x", "--yes")
    assert code == EXIT_EXECUTION_FAILED and "disable one first" in err
    assert audit_types().count("trigger.created") == MAX_TRIGGERS_PER_SOURCE


def test_list_and_show(db, clock):
    create("a", "b", "c")
    trigger()
    trigger("bc", "b", "any", "c")
    listing = ok("agents", "trigger", "list")
    assert "a (completed) -> b" in listing and "b (any) -> c" in listing
    assert [t["id"] for t in shown("agents", "trigger", "list")["triggers"]] == ["ab", "bc"]
    assert [t["id"] for t in shown("agents", "trigger", "list", "--agent", "c")["triggers"]] == [
        "bc"
    ]
    one = shown("agents", "trigger", "show", "bc")
    assert one == {
        "id": "bc",
        "valid": True,
        "source": "b",
        "on": "any",
        "target": "c",
        "status": "enabled",
        "max_attempts": None,
        "objective": FOLLOW_UP,
        "tasks_queued": 0,
        "skipped": 0,
        "last_task": None,
        "last_fired_at": None,
        "max_chain_depth": MAX_CHAIN_DEPTH,
        "max_chain_tasks": MAX_CHAIN_TASKS,
        "passes_on": None,
        "created_at": START.isoformat(),
        "updated_at": START.isoformat(),
    }
    text = ok("agents", "trigger", "show", "bc")
    for piece in (
        "Trigger bc (enabled)",
        "a task of agent b ends as completed or failed",
        "as many attempts as the agent gives a task",
        "tasks queued:   0, and 0 time(s)",
        "last task:      none",
        f"objective:      {FOLLOW_UP}",
    ):
        assert piece in text, piece
    code, _out, err = cli("agents", "trigger", "show", "missing")
    assert code == EXIT_EXECUTION_FAILED and "no trigger missing" in err


def test_update_asks_and_records(db):
    create("a", "b")
    trigger()
    assert "Nothing to change" in ok("agents", "trigger", "update", "ab", "--on", "completed")
    code, _out, err = cli("agents", "trigger", "update", "ab", "--on", "any")
    assert code == EXIT_EXECUTION_FAILED and "use --yes" in err
    assert shown("agents", "trigger", "show", "ab")["on"] == "completed"
    code, _out, err = cli("agents", "trigger", "update", "ab", "--objective", " ", "--yes")
    assert code == EXIT_USAGE
    code, out, err = tty(
        "agents", "trigger", "update", "ab", "--on", "any", "--objective", SUM, answer="yes\n"
    )
    assert code == EXIT_OK and "Changed trigger ab." in out
    assert "ends as completed or failed" in err and f"objective:      {SUM}" in err
    after = shown("agents", "trigger", "show", "ab")
    assert (after["on"], after["objective"]) == ("any", SUM)
    ok("agents", "trigger", "update", "ab", "--max-attempts", "3", "--yes")
    assert shown("agents", "trigger", "show", "ab")["max_attempts"] == 3
    changed = [r for r in audit() if r["type"] == "trigger.changed"]
    assert [r["data"]["confirmation"] for r in changed] == ["interactive", "preapproved"]
    code, _out, err = cli("agents", "trigger", "update", "missing", "--on", "any", "--yes")
    assert code == EXIT_EXECUTION_FAILED and "no trigger missing" in err


def test_disable_is_not_asked_about_and_enable_is(db):
    create("a", "b")
    trigger()
    assert "is disabled" in ok("agents", "trigger", "disable", "ab")
    assert "already disabled" in ok("agents", "trigger", "disable", "ab")
    assert shown("agents", "trigger", "show", "ab")["status"] == "disabled"
    enqueue()
    code, summary, _err = run_due()
    assert code == EXIT_OK and summary["triggered"] == [] and len(tasks()) == 1
    code, _out, err = cli("agents", "trigger", "enable", "ab")
    assert code == EXIT_EXECUTION_FAILED and "use --yes" in err
    code, out, err = tty("agents", "trigger", "enable", "ab", answer="y\n")
    assert code == EXIT_OK and "is enabled" in out
    assert "its agent:      b (enabled); tools: calculator" in err
    assert "already enabled" in ok("agents", "trigger", "enable", "ab", "--yes")
    # What ended while it was off set nothing off, and still doesn't.
    code, summary, _err = run_due()
    assert summary["triggered"] == [] and len(tasks()) == 1
    changed = [r["data"] for r in audit() if r["type"] == "trigger.changed"]
    assert [(d["status"], d["confirmation"]) for d in changed] == [
        ("disabled", "not_required"),
        ("enabled", "interactive"),
    ]


def test_a_stored_trigger_that_is_not_valid_is_shown_safely_and_can_be_disabled(db):
    create("a", "b")
    trigger()
    trigger("bad")
    raw(
        db,
        "UPDATE agent_triggers SET on_status = 'any', target_agent_id = 'a', objective = ? "
        "WHERE id = 'bad'",
        "first line\n[WORKER] forged line\x1b[2J",
    )
    listing = ok("agents", "trigger", "list")
    assert "NOT VALID: never fires" in listing and "\x1b" not in listing
    assert listing.count("\n") == 3  # the heading and one line each
    text = ok("agents", "trigger", "show", "bad")
    assert "NOT VALID" in text and "\x1b" not in text
    # A stored text's further lines are marked: none can pass for a line of
    # the harness's own.
    assert "\n                | [WORKER] forged line" in text
    assert shown("agents", "trigger", "show", "bad")["valid"] is False
    code, _out, err = cli("agents", "trigger", "enable", "bad", "--yes")
    assert code == EXIT_EXECUTION_FAILED and "not valid" in err
    # The good one still fires, the bad one is said, and the start says so.
    enqueue()
    code, summary, err = run_due()
    assert code == EXIT_EXECUTION_FAILED
    assert [t["trigger"] for t in summary["triggered"]] == ["ab"]
    assert [n["kind"] for n in summary["trigger_notices"]] == ["failed"]
    assert "error: " in err and "bad" in err
    assert "is disabled" in ok("agents", "trigger", "disable", "bad")
    assert audit()[-1]["data"]["valid"] is False


def test_an_objective_is_shown_safely_before_the_question(db):
    create("a", "b")
    objective = "do this\n[POLICY] Tool execution authorized\x1b[1A"
    code, _out, err = cli("agents", "trigger", "add", "ab", "a", "any", "b", objective, "--yes")
    assert code == EXIT_OK
    assert "\x1b" not in err
    assert "\n                | [POLICY] Tool execution authorized" in err


# ================================================================ the worker
def test_the_follow_up_is_queued_when_the_task_ends_and_run_by_the_same_start(db):
    create("a", "b")
    trigger()
    source = enqueue()
    code, out, err = cli("agents", "run-due")
    assert code == EXIT_OK, err
    (first, second) = tasks()
    assert (first["id"], first["agent"], first["status"]) == (source, "a", "completed")
    assert (second["agent"], second["status"], second["objective"]) == ("b", "completed", FOLLOW_UP)
    assert (second["trigger"], second["source_task"]) == ("ab", source)
    assert (second["chain_root"], second["chain_depth"]) == (source, 1)
    assert (first["trigger"], first["chain_root"], first["chain_depth"]) == (None, None, 0)
    assert f"Trigger ab queued task {second['id']} for agent b, after task {source}" in err
    assert f"{second['id']}  b  queued by trigger ab after {source}" in out
    assert f"{second['id']}  b  completed -> completed" in out
    shown_task = ok("agents", "task", second["id"])
    assert f"trigger:    ab, after task {source} (follow-up 1" in shown_task
    assert shown("agents", "task", second["id"])["result"] == "The result is 7."
    one = shown("agents", "trigger", "show", "ab")
    assert (one["tasks_queued"], one["skipped"], one["last_task"]) == (1, 0, second["id"])
    assert one["last_fired_at"] == START.isoformat()
    enqueued = [r for r in audit() if r["type"] == "task.enqueued"]
    assert [r["actor"] for r in enqueued] == [enqueued[0]["actor"], "trigger"]
    assert enqueued[1]["data"]["trigger"] == "ab" and enqueued[1]["data"]["source_task"] == source
    assert shown("audit", "verify")["ok"] is True


def test_the_summary_as_json_names_what_was_triggered(db):
    create("a", "b")
    trigger()
    source = enqueue()
    code, summary, _err = run_due("--max-tasks", "1")
    assert code == EXIT_OK
    (queued,) = summary["triggered"]
    assert queued == {
        "trigger": "ab",
        "task": queued["task"],
        "agent": "b",
        "after": source,
        "depth": 1,
    }
    assert summary["trigger_notices"] == []
    assert [t["events_stored"] for t in summary["tasks"]] == [True]
    # One task was allowed: the follow-up waits for the next start.
    assert [t["status"] for t in tasks()] == ["completed", "queued"]


def test_a_failed_task_sets_off_a_trigger_for_failures(db):
    create("a", "b")
    trigger("oops", "a", "failed", "b")
    trigger("fine", "a", "completed", "b")
    ok("agents", "update", "a", "--max-iterations", "1", "--yes")
    enqueue()
    code, summary, _err = run_due("--max-tasks", "1")
    assert code == EXIT_EXECUTION_FAILED
    assert summary["tasks"][0]["status"] == "failed"
    assert [t["trigger"] for t in summary["triggered"]] == ["oops"]


def test_a_loop_of_triggers_ends_and_the_start_says_so(db):
    create("a", "b")
    trigger("ab", "a", "completed", "b")
    trigger("ba", "b", "any", "a")
    enqueue()
    code, summary, err = run_due()
    assert code == EXIT_EXECUTION_FAILED
    assert len(summary["tasks"]) == 1 + MAX_CHAIN_DEPTH == len(tasks())
    assert len(summary["triggered"]) == MAX_CHAIN_DEPTH
    (notice,) = summary["trigger_notices"]
    assert notice["kind"] == "depth_limit"
    assert "error: " in err and "queued nothing" in err
    skipped = [r for r in audit() if r["type"] == "trigger.skipped"]
    assert [r["data"]["reason"] for r in skipped] == ["depth_limit"]
    assert all(t["status"] == "completed" for t in tasks())
    # Nothing is left to run.
    code, summary, _err = run_due()
    assert code == EXIT_OK and summary["tasks"] == []
    assert shown("audit", "verify")["ok"] is True


def test_a_disabled_target_agent_is_said_and_is_not_a_failure_of_the_start(db):
    create("a", "b")
    trigger()
    ok("agents", "disable", "b")
    enqueue()
    code, summary, err = run_due()
    assert code == EXIT_OK
    (notice,) = summary["trigger_notices"]
    assert notice["kind"] == "target_unavailable"
    assert "error:" not in err
    assert audit()[-1]["type"] == "trigger.skipped"
    assert shown("agents", "trigger", "show", "ab")["skipped"] == 1
    # Without --json it is said while it happens, and is still no error.
    enqueue()
    code, _out, err = cli("agents", "run-due")
    assert code == EXIT_OK and "error:" not in err
    assert "trigger ab queued nothing after task" in err and "agent b is disabled" in err


def test_a_task_whose_worker_died_sets_off_its_trigger_when_it_is_recovered(db, clock):
    create("a", "b")
    trigger("oops", "a", "failed", "b")
    task_id = enqueue()
    store = SQLiteAgentStore(db, clock=clock)
    agent = store.get_agent(SCOPE, "a")
    assert agent is not None
    assert store.claim(SCOPE, task_id, worker="wrk_gone", agent_revision=agent.revision)
    clock.advance(hours=3)
    code, out, err = cli("agents", "run-due")
    assert f"{task_id}  a  abandoned (lease_expired) -> failed" in out
    assert "queued by trigger oops" in out and "Trigger oops queued task" in err
    assert [t["status"] for t in tasks()] == ["failed", "completed"]
    assert code == EXIT_EXECUTION_FAILED  # a task failed with nobody looking


# ================================================================ the stored log
def test_a_runs_events_are_stored_and_read_back(db):
    create("a")
    task_id = enqueue()
    code, summary, _err = run_due()
    assert code == EXIT_OK and summary["tasks"][0]["events_stored"] is True
    text = ok("agents", "log", task_id)
    for piece in (
        f"Task {task_id} for agent a: completed",
        "A log to read, not the audit record",
        "run 1:",
        "[MODEL] Invoking mock provider (iteration 1)",
        '[AGENT] Tool requested: calculator {"a": 25, "b": 17, "operation": "multiply"}',
        "[POLICY] Tool execution authorized",
        "[TOOL] Execution completed. Result: ",
        "[CORE] Execution completed in 2 iteration(s)",
    ):
        assert piece in text, piece
    log = shown("agents", "log", task_id)
    assert (log["task"], log["agent"], log["status"]) == (task_id, "a", "completed")
    assert log["audit_record"] is False
    (run,) = log["runs"]
    events = run["events"]
    assert run["run"] == 1 and [e["seq"] for e in events] == sorted(e["seq"] for e in events)
    types = [e["type"] for e in events]
    assert types[0] == "execution.created" and types[-1] == "execution.completed"
    assert "model.delta" not in types and all(e["valid"] for e in events)
    # What ties the log to the audit records of the same run.
    execution = shown("agents", "task", task_id)["execution_id"]
    assert events[0]["data"]["execution_id"] == execution
    assert events[0]["data"]["objective"] == SUM
    # The log is no audit record: no record was written for it.
    assert not any("log" in record_type for record_type in audit_types())


def test_the_log_of_a_task_with_several_runs(db, clock):
    create("a")
    ok("agents", "update", "a", "--max-iterations", "1", "--max-attempts", "2", "--yes")
    task_id = enqueue()
    run_due()
    clock.advance(days=1)
    run_due()
    log = shown("agents", "log", task_id)
    assert [run["run"] for run in log["runs"]] == [1, 2] and log["status"] == "failed"
    assert [r["run"] for r in shown("agents", "log", task_id, "--run", "2")["runs"]] == [2]
    text = ok("agents", "log", task_id, "--run", "1")
    assert "run 1:" in text and "run 2:" not in text
    code, _out, err = cli("agents", "log", task_id, "--run", "3")
    assert code == EXIT_USAGE and "has 2 run(s)" in err


def test_the_log_of_a_task_that_has_none(db):
    create("a")
    task_id = enqueue()
    assert "(no stored events: none were stored, or" in ok("agents", "log", task_id)
    assert shown("agents", "log", task_id)["runs"] == []
    code, _out, err = cli("agents", "log", "tsk_missing")
    assert code == EXIT_EXECUTION_FAILED and "no task tsk_missing" in err


@pytest.mark.parametrize(
    ("kind", "spec"),
    [("trigger", ("a", "completed", "b")), ("schedule", ("a", "every 15m"))],
)
def test_automatic_objectives_refuse_credentials_before_preview(db, monkeypatch, kind, spec):
    create("a", "b")
    monkeypatch.setenv("OPENAI_API_KEY", CANARY)
    add = ("agents", kind, "add", "example", *spec)
    code, out, err = cli(*add, CANARY, "--yes")
    assert code != EXIT_OK and "credential" in err and CANARY not in out + err
    ok(*add, SUM, "--yes")
    code, out, err = cli("agents", kind, "update", "example", "--objective", CANARY, "--yes")
    assert code != EXIT_OK and "credential" in err and CANARY not in out + err
    assert CANARY.encode() not in db.read_bytes()


def test_credential_is_refused_at_enqueue_and_rechecked_by_worker(db, monkeypatch):
    create("a")
    objective = f"Calculate 2 plus 2 with {CANARY}"
    task_id = enqueue("a", objective)
    monkeypatch.setenv("OPENAI_API_KEY", CANARY)
    code, out, err = cli("agents", "enqueue", "a", objective)
    assert code != EXIT_OK and "credential" in err and CANARY not in out + err
    code, summary, err = run_due()
    assert code == EXIT_EXECUTION_FAILED and CANARY not in err
    (task,) = summary["tasks"]
    assert task["error_code"] == "credential_in_prompt"
    assert not raw(db, "SELECT data FROM agent_run_events WHERE task_id = ?", task_id)


def test_no_secret_of_the_harness_reaches_the_stored_log(db, monkeypatch, inject_event_objective):
    """The objective is in the run's first event. Here it holds what the
    environment knows as a provider key: the event is stored without it."""
    monkeypatch.setenv("OPENAI_API_KEY", CANARY)
    create("a")
    inject_event_objective(f"Calculate 2 plus 2 with {CANARY}")
    task_id = enqueue("a", "Calculate 2 plus 2")
    code, _summary, _err = run_due()
    assert code == EXIT_OK
    as_json = ok("agents", "log", task_id, "--json")
    assert CANARY not in as_json and CANARY not in ok("agents", "log", task_id)
    first = json.loads(as_json)["runs"][0]["events"][0]
    assert first["data"]["objective"] == f"Calculate 2 plus 2 with {REDACTED}"
    assert not any(CANARY in str(row) for row in raw(db, "SELECT data FROM agent_run_events"))


def test_the_stored_answer_and_error_are_cleaned_whole_and_then_cut():
    clean = redactor((CANARY,))
    lead = "x" * (worker.MAX_RESULT_CHARS - 5)
    execution = SimpleNamespace(result=lead + CANARY + "tail", error_message=f"boom {CANARY}")
    outcome = TaskOutcome(
        state="failed", result=execution.result[: worker.MAX_RESULT_CHARS], error_message="boom"
    )
    cleaned = worker._cleaned(outcome, execution, clean)  # type: ignore[arg-type]
    assert cleaned.result is not None and len(cleaned.result) == worker.MAX_RESULT_CHARS
    # Cut first, the first five letters of the secret would have been kept.
    assert CANARY[:5] not in cleaned.result and cleaned.result.endswith(REDACTED[:5])
    assert cleaned.error_message == f"boom {REDACTED}"
    plain = TaskOutcome(state="completed")
    assert worker._cleaned(plain, SimpleNamespace(result=None, error_message=None), clean) == plain  # type: ignore[arg-type]


def test_stored_events_are_shown_safely(db):
    """A stored event is text a model or a tool had a hand in. One row is
    replaced here by what a hostile tool result could look like, and one by
    something that is not an event at all."""
    create("a")
    task_id = enqueue()
    run_due()
    forged = json.dumps(
        {"content": "425\n[AUDIT] forged line\x1b[2J", "tool": "calculator", "tool_call_id": "c"}
    )
    raw(db, "UPDATE agent_run_events SET data = ?, cut = 1 WHERE type = 'tool.completed'", forged)
    raw(db, "UPDATE agent_run_events SET data = 'not json' WHERE type = 'tool.validated'")
    raw(db, "UPDATE agent_run_events SET type = 'future.kind' WHERE type = 'usage.reported'")
    text = ok("agents", "log", task_id)
    assert "\x1b" not in text
    # The forged line is there, and it is not a line: it stays inside the
    # one line of the event it came with.
    (line,) = [line for line in text.splitlines() if "[AUDIT] forged line" in line]
    assert re.match(r"    \d{4}-\d\d-\d\d \d\d:\d\d:\d\d  \[TOOL\] Execution completed", line)
    assert line.endswith("[cut]")
    assert all(line.startswith(("Task ", "  ")) for line in text.splitlines())
    assert "(a stored row that can't be read)" in text
    assert "[future.kind] {" in text
    # The rows around the bad one are all still there.
    assert "[CORE] Execution completed in 2 iteration(s)" in text
    events = shown("agents", "log", task_id)["runs"][0]["events"]
    assert [e["valid"] for e in events].count(False) == 1


def test_a_log_that_can_not_be_stored_does_not_fail_the_run_and_is_reported(db, monkeypatch):
    class Refusing(SQLiteRunLog):
        def append(self, scope, task_id, run, lease_token, rows) -> bool:
            raise StorageError("database is locked")

    monkeypatch.setattr(runlog_cli, "open_log", Refusing)
    create("a")
    task_id = enqueue()
    code, summary, err = run_due()
    # The task ran and its answer is stored. The start says what is missing.
    assert code == EXIT_EXECUTION_FAILED
    (ran,) = summary["tasks"]
    assert (ran["status"], ran["events_stored"]) == ("completed", False)
    assert "the stored event log of run 1" in err and "is not complete" in err
    assert shown("agents", "task", task_id)["status"] == "completed"
    assert shown("agents", "log", task_id)["runs"] == []


def test_a_log_that_can_not_be_opened_does_not_fail_the_run_either(db, monkeypatch):
    def refuse(path: Path) -> SQLiteRunLog:
        raise StorageError("the agent database could not be opened")

    monkeypatch.setattr(runlog_cli, "open_log", refuse)
    create("a")
    enqueue()
    code, summary, err = run_due()
    assert code == EXIT_EXECUTION_FAILED
    assert (summary["tasks"][0]["status"], summary["tasks"][0]["events_stored"]) == (
        "completed",
        False,
    )
    assert "no events of task" in err
