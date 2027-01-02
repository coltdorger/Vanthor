"""What the review of v0.5 slice 3 found, at the commands (ADR-0020, 11.7).

In-process, with the mock provider and a clock that is handed in. Each test
names the finding it closes. The storage and the sink below the commands are
in ``tests/unit/test_slice3_review_fixes.py``.
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.plugin_helpers import Tty
from tests.unit.test_slice3_review_fixes import older, schema, strict, version
from vanthor.cli import agents as agents_cli
from vanthor.cli import schedules as schedules_cli
from vanthor.cli import triggers as triggers_cli
from vanthor.cli import worker
from vanthor.cli.main import EXIT_EXECUTION_FAILED, EXIT_OK, EXIT_USAGE, main
from vanthor.memory import Scope
from vanthor.memory.sqlite import LATEST_VERSION
from vanthor.memory.sqlite_agents import SQLiteAgentStore
from vanthor.memory.sqlite_schedules import SQLiteScheduleStore
from vanthor.memory.sqlite_triggers import SQLiteTriggerStore
from vanthor.runtime.agent import AgentRuntime
from vanthor.security.secrets import REDACTED, RESERVED_VARIABLES

SCOPE = Scope(user_id="local", workspace_id="personal")
START = datetime(2026, 11, 26, 12, 7, tzinfo=UTC)
SUM = "Calculate 25 multiplied by 17"
# Letters only, so that it can't be part of an ID, a digest or a number.
CANARY = "ZQXcanaryJKVsecretWYP"


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now


def cli(*argv: str):
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), stdout=out, stderr=err, stdin=io.StringIO())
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
    for name in RESERVED_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "data" / "vanthor.db"
    monkeypatch.setenv("VANTHOR_DB_PATH", str(path))
    return path


@pytest.fixture(autouse=True)
def clock(monkeypatch) -> Clock:
    """Every store a command opens, to write or to look, tells this time."""
    clock = Clock()
    for module in (worker, agents_cli):
        monkeypatch.setattr(module, "open_store", lambda p: SQLiteAgentStore(p, clock=clock))
    for module in (worker, schedules_cli):
        monkeypatch.setattr(
            module, "open_schedule_store", lambda p: SQLiteScheduleStore(p, clock=clock)
        )
    monkeypatch.setattr(
        triggers_cli, "open_trigger_store", lambda p: SQLiteTriggerStore(p, clock=clock)
    )
    for module in (worker, agents_cli, schedules_cli, triggers_cli):
        monkeypatch.setattr(
            module, "read_store", lambda p: SQLiteAgentStore(p, clock=clock, read_only=True)
        )
    for module in (worker, agents_cli, schedules_cli):
        monkeypatch.setattr(
            module,
            "read_schedule_store",
            lambda p: SQLiteScheduleStore(p, clock=clock, read_only=True),
        )
    monkeypatch.setattr(
        triggers_cli,
        "read_trigger_store",
        lambda p: SQLiteTriggerStore(p, clock=clock, read_only=True),
    )
    return clock


def create(*agents: str) -> None:
    for agent in agents:
        ok("agents", "create", agent, "--tool", "calculator", "--yes")


def enqueue(agent: str = "a", objective: str = SUM) -> str:
    return shown("agents", "enqueue", agent, objective)["id"]


def raw(db: Path, sql: str, *values: object) -> list[tuple]:
    connection = sqlite3.connect(db)
    try:
        rows = connection.execute(sql, values).fetchall()
        connection.commit()
        return rows
    finally:
        connection.close()


# ================================================================ M3: looking migrates nothing
LOOKS = (
    (("agents", "list"), EXIT_OK, "a  "),
    (("agents", "list", "--json"), EXIT_OK, '"id": "a"'),
    (("agents", "show", "a"), EXIT_OK, "calculator"),
    (("agents", "tasks"), EXIT_OK, "tsk_old"),
    (("agents", "tasks", "--json"), EXIT_OK, "tsk_old"),
    (("agents", "task", "tsk_old"), EXIT_OK, "The result is 4."),
    (("agents", "task", "tsk_old", "--json"), EXIT_OK, "The result is 4."),
    (("agents", "task", "tsk_missing"), EXIT_EXECUTION_FAILED, "there is no task tsk_missing"),
    (("agents", "log", "tsk_old"), EXIT_OK, "Task tsk_old for agent a: completed"),
    (("agents", "log", "tsk_old", "--json"), EXIT_OK, '"runs": []'),
    (("agents", "log", "tsk_missing"), EXIT_EXECUTION_FAILED, "there is no task tsk_missing"),
    (("agents", "schedule", "list"), EXIT_OK, "(none"),
    (("agents", "schedule", "list", "--json"), EXIT_OK, '"schedules": []'),
    (("agents", "schedule", "show", "tick"), EXIT_EXECUTION_FAILED, "there is no schedule tick"),
    (("agents", "trigger", "list"), EXIT_OK, "(none"),
    (("agents", "trigger", "list", "--json"), EXIT_OK, '"triggers": []'),
    (("agents", "trigger", "show", "ab"), EXIT_EXECUTION_FAILED, "there is no trigger ab"),
)


@pytest.mark.parametrize("old", [7, 8])
@pytest.mark.parametrize(("argv", "expected", "said"), LOOKS, ids=lambda v: " ".join(v[1:4]) if isinstance(v, tuple) else None)  # fmt: skip
def test_m3_a_command_that_looks_leaves_an_older_database_at_its_version(
    db, monkeypatch, old, argv, expected, said
):
    """`agents list`, `log`, `task` and `schedule list` took a database from
    8 to 9 (and from 7) by being asked a question. They read it as it is."""
    _task, before = older(db, old, monkeypatch, workspace="personal")
    assert version(db) == old
    code, out, err = cli(*argv)
    assert code == expected, err
    assert said in (out if code == EXIT_OK else err)
    assert version(db) == old and schema(db) == before


@pytest.mark.parametrize("old", [7, 8])
def test_m3_what_an_older_database_holds_is_shown_as_it_is(db, monkeypatch, old):
    older(db, old, monkeypatch, workspace="personal")
    task = shown("agents", "task", "tsk_old")
    assert (task["status"], task["result"], task["agent"]) == ("completed", "The result is 4.", "a")
    assert (task["trigger"], task["chain_depth"]) == (None, 0)
    assert [run["outcome"] for run in task["runs"]] == ["completed"]
    assert [agent["id"] for agent in shown("agents", "list")["agents"]] == ["a", "b"]
    assert version(db) == old


# What can end a command that changes something, before it changes anything.
REFUSED = (
    # A typo in a name, of the trigger or of an agent.
    (("agents", "trigger", "enable", "nope", "--yes"), EXIT_EXECUTION_FAILED),
    (("agents", "trigger", "update", "nope", "--on", "any", "--yes"), EXIT_EXECUTION_FAILED),
    (("agents", "trigger", "disable", "nope"), EXIT_EXECUTION_FAILED),
    (("agents", "trigger", "add", "t", "a", "any", "zzz", "x", "--yes"), EXIT_EXECUTION_FAILED),
    (("agents", "trigger", "add", "t", "zzz", "any", "b", "x", "--yes"), EXIT_EXECUTION_FAILED),
    # What was typed can't be used.
    (("agents", "trigger", "add", "t", "a", "any", "a", "x", "--yes"), EXIT_USAGE),
    (("agents", "trigger", "add", "t", "a", "any", "b", " ", "--yes"), EXIT_USAGE),
    (("agents", "trigger", "add", "t", "a", "any", "b", "x", "--max-attempts", "0", "--yes"), EXIT_USAGE),
    (("agents", "trigger", "update", "nope", "--max-attempts", "0", "--yes"), EXIT_USAGE),
    # Not confirmed: no terminal and no --yes.
    (("agents", "trigger", "add", "t", "a", "any", "b", "x"), EXIT_EXECUTION_FAILED),
    (("agents", "schedule", "add", "tick", "a", "every 1h", "x"), EXIT_EXECUTION_FAILED),
    (("agents", "schedule", "add", "tick", "zzz", "every 1h", "x", "--yes"), EXIT_EXECUTION_FAILED),
    (("agents", "schedule", "enable", "nope", "--yes"), EXIT_EXECUTION_FAILED),
    (("agents", "schedule", "update", "nope", "--when", "every 2h", "--yes"), EXIT_EXECUTION_FAILED),
    (("agents", "update", "a", "--description", "other"), EXIT_EXECUTION_FAILED),
    (("agents", "update", "zzz", "--description", "other", "--yes"), EXIT_EXECUTION_FAILED),
    (("agents", "enable", "zzz", "--yes"), EXIT_EXECUTION_FAILED),
    (("agents", "disable", "zzz"), EXIT_EXECUTION_FAILED),
    (("agents", "enqueue", "zzz", "x"), EXIT_EXECUTION_FAILED),
    (("agents", "enqueue", "a", " "), EXIT_USAGE),
    (("agents", "enqueue", "a", "x", "--max-attempts", "0"), EXIT_USAGE),
    (("agents", "cancel", "tsk_missing"), EXIT_EXECUTION_FAILED),
    (("agents", "retry", "tsk_missing"), EXIT_EXECUTION_FAILED),
    (("agents", "run-due", "--agent", "zzz"), EXIT_USAGE),
)  # fmt: skip


@pytest.mark.parametrize("old", [7, 8])
@pytest.mark.parametrize(("argv", "expected"), REFUSED, ids=lambda v: " ".join(v[1:6]) if isinstance(v, tuple) else None)  # fmt: skip
def test_m3_a_change_that_is_refused_or_not_confirmed_migrates_nothing(
    db, monkeypatch, old, argv, expected
):
    """`trigger add` and `trigger enable` brought the database up to date and
    then failed. Everything that can end a command without a change is now
    said first, with the store that only looks."""
    _task, before = older(db, old, monkeypatch, workspace="personal")
    code, out, err = cli(*argv)
    assert code == expected, (out, err)
    assert version(db) == old and schema(db) == before


def test_m3_an_answer_of_no_migrates_nothing_and_a_yes_does(db, monkeypatch):
    _task, before = older(db, 8, monkeypatch, workspace="personal")
    argv = ("agents", "trigger", "add", "ab", "a", "completed", "b", "Calculate 3 plus 4")
    code, _out, err = tty(*argv, answer="n\n")
    assert code == EXIT_EXECUTION_FAILED and "Nothing was changed (not confirmed)" in err
    # The whole preview was on the screen, read from the database as it is.
    assert "its agent:      b (enabled); tools: calculator" in err
    assert version(db) == 8 and schema(db) == before
    code, out, err = tty(*argv, answer="y\n")
    assert code == EXIT_OK, err
    assert "Stored trigger ab: a (completed) -> b." in out
    # The write is what brought it up to date.
    assert version(db) == LATEST_VERSION
    assert [t["id"] for t in shown("agents", "trigger", "list")["triggers"]] == ["ab"]
    # Twice is still refused, now by the look.
    code, _out, err = cli(*argv, "--yes")
    assert code == EXIT_EXECUTION_FAILED and "there already is a trigger ab" in err


def test_m3_storing_a_schedule_is_what_brings_a_database_of_slice_1_up_to_date(db, monkeypatch):
    _task, before = older(db, 7, monkeypatch, workspace="personal")
    argv = ("agents", "schedule", "add", "tick", "a", "every 1h", "Calculate 3 plus 4")
    code, _out, err = tty(*argv, answer="n\n")
    assert code == EXIT_EXECUTION_FAILED and "first firing:" in err
    assert version(db) == 7 and schema(db) == before
    ok(*argv, "--yes")
    assert version(db) == LATEST_VERSION
    assert [s["id"] for s in shown("agents", "schedule", "list")["schedules"]] == ["tick"]


def test_m3_a_write_brings_an_older_database_up_to_date_and_keeps_what_was_in_it(db, monkeypatch):
    older(db, 8, monkeypatch, workspace="personal")
    task_id = enqueue("a")
    assert version(db) == LATEST_VERSION
    assert [task["id"] for task in shown("agents", "tasks")["tasks"]] == [task_id, "tsk_old"]
    assert shown("agents", "task", "tsk_old")["result"] == "The result is 4."


# ================================================================ L4: what queues work by itself
def test_l4_enabling_an_agent_names_the_triggers_and_schedules_that_queue_work_for_it(db):
    create("a", "b", "c")
    ok("agents", "trigger", "add", "ab", "a", "completed", "b", "Calculate 3 plus 4", "--yes")
    ok("agents", "trigger", "add", "cb", "c", "any", "b", "Calculate 3 plus 4", "--yes")
    ok("agents", "trigger", "add", "off", "c", "failed", "b", "Calculate 3 plus 4", "--yes")
    ok("agents", "trigger", "disable", "off")
    # One it sets off itself: that queues work for another agent, not for it.
    ok("agents", "trigger", "add", "ba", "b", "failed", "a", "Calculate 3 plus 4", "--yes")
    ok("agents", "schedule", "add", "nightly", "b", "daily 03:00", "Calculate 1 plus 1", "--yes")
    ok("agents", "disable", "b")
    code, _out, err = tty("agents", "enable", "b", answer="no\n")
    assert code == EXIT_EXECUTION_FAILED
    before, question = err.split("Enable agent b", 1)
    assert before.splitlines() == [
        "  schedule nightly (daily 03:00 UTC) is enabled: it queues a task for this agent "
        "each time it is due",
        "  trigger ab is enabled: it queues a task for this agent each time a task of agent "
        "a ends as completed",
        "  trigger cb is enabled: it queues a task for this agent each time a task of agent "
        "c ends as completed or failed",
    ]
    assert "nobody watching." in question and "Nothing was changed" in question
    assert shown("agents", "show", "b")["status"] == "disabled"
    # An agent nothing queues work for is asked the short question, as before.
    ok("agents", "disable", "c")
    code, _out, err = tty("agents", "enable", "c", answer="no\n")
    assert err.startswith("Enable agent c for")


def test_l4_changing_an_agent_names_them_too(db):
    """Other tools for an agent are other tools for every follow-up and
    every scheduled task it is given, so the question shows which."""
    create("a", "b")
    ok("agents", "trigger", "add", "ab", "a", "completed", "b", "Calculate 3 plus 4", "--yes")
    ok("agents", "schedule", "add", "nightly", "b", "daily 03:00", "Calculate 1 plus 1", "--yes")
    code, _out, err = tty("agents", "update", "b", "--no-tools", answer="no\n")
    assert code == EXIT_EXECUTION_FAILED
    before, _question = err.split("Change agent b", 1)
    assert before.splitlines()[-2:] == [
        "  schedule nightly (daily 03:00 UTC) is enabled: it queues a task for this agent "
        "each time it is due",
        "  trigger ab is enabled: it queues a task for this agent each time a task of agent "
        "a ends as completed",
    ]
    assert shown("agents", "show", "b")["config"]["tools"] == ["calculator"]
    # The source of a trigger is not what the trigger queues work for.
    code, _out, err = tty("agents", "update", "a", "--no-tools", answer="no\n")
    assert "trigger" not in err and "schedule" not in err
    # Registering an agent has nothing to name.
    code, _out, err = tty("agents", "create", "new", "--tool", "calculator", answer="no\n")
    assert "queues a task" not in err


# ================================================================ M1: the events file
def events_of(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_m1_a_background_runs_events_file_and_console_hold_no_secret(
    db, monkeypatch, tmp_path, inject_event_objective
):
    """The stored log refused the value, and `--events-file` wrote the same
    events next to it as they were."""
    monkeypatch.setenv("OPENAI_API_KEY", CANARY)
    create("a")
    objective = f"Calculate 2 plus 2 with {CANARY}"
    inject_event_objective(objective)
    task_id = enqueue("a", "Calculate 2 plus 2")
    file = tmp_path / "ev.jsonl"
    code, _out, err = cli("agents", "run-due", "--events-file", str(file))
    assert code == EXIT_OK, err
    text = file.read_text(encoding="utf-8")
    assert CANARY not in text and CANARY[:12] not in text and CANARY[-12:] not in text
    events = events_of(file)
    assert events[0]["type"] == "execution.created"
    assert events[0]["data"]["objective"] == objective.replace(CANARY, REDACTED)
    assert events[-1]["type"] == "execution.completed"
    assert events[-1]["data"]["result"] == "The result is 4."
    # The same events as the stored log has, in the same order.
    stored = shown("agents", "log", task_id)["runs"][0]["events"]
    assert [e["type"] for e in events] == [e["type"] for e in stored]
    # The console lines of that start (cron mails them) hold none either.
    assert CANARY not in err and "[CORE] Execution completed" in err


def test_m1_the_events_file_is_cleaned_and_not_cut(
    db, monkeypatch, tmp_path, inject_event_objective
):
    monkeypatch.setenv("OPENAI_API_KEY", CANARY)
    create("a")
    long = "x" * 5000
    inject_event_objective(f"Calculate 2 plus 2. {long} {CANARY}")
    enqueue("a", "Calculate 2 plus 2")
    file = tmp_path / "ev.jsonl"
    code, _out, err = cli("agents", "run-due", "--quiet", "--events-file", str(file))
    assert code == EXIT_OK, err
    first = events_of(file)[0]["data"]["objective"]
    assert first == f"Calculate 2 plus 2. {long} {REDACTED}"


def test_m1_the_events_file_of_a_run_at_the_terminal_is_cleaned_the_same_way(
    db, monkeypatch, tmp_path, inject_event_objective
):
    monkeypatch.setenv("OPENAI_API_KEY", CANARY)
    file = tmp_path / "run.jsonl"
    inject_event_objective(f"Calculate 2 plus 2 with {CANARY}")
    code, out, _err = cli("run", "Calculate 2 plus 2", "--quiet", "--events-file", str(file))
    assert code == EXIT_OK and "4" in out
    text = file.read_text(encoding="utf-8")
    assert CANARY not in text and REDACTED in text
    types = [event["type"] for event in events_of(file)]
    assert types[0] == "execution.created" and types[-1] == "execution.completed"


# ================================================================ L8: a claim that was lost
def test_l8_a_run_whose_claim_was_lost_reports_that_its_events_are_not_stored(db, monkeypatch):
    """The store refuses the events of a worker that no longer holds the
    task, and the summary said "events_stored": true all the same."""
    create("a")
    task_id = enqueue()
    real_run = AgentRuntime.run

    async def taken_back_before_it_starts(self, objective, **options):
        # While this worker was getting ready, its lease ran out and another
        # start of the worker took the task back.
        future = START + timedelta(hours=2)
        assert SQLiteAgentStore(db, clock=lambda: future).recover_expired(SCOPE)
        return await real_run(self, objective, **options)

    monkeypatch.setattr(AgentRuntime, "run", taken_back_before_it_starts)
    code, out, _err = cli("agents", "run-due", "--json")
    assert code == EXIT_EXECUTION_FAILED
    (ran,) = json.loads(out)["tasks"]
    assert (ran["status"], ran["recorded"], ran["events_stored"]) == ("lease_lost", False, False)
    # Nothing of that run is in the log.
    assert shown("agents", "log", task_id)["runs"] == []


def test_l8_a_run_that_kept_its_claim_still_reports_its_events_as_stored(db):
    create("a")
    enqueue()
    code, out, _err = cli("agents", "run-due", "--json")
    (ran,) = json.loads(out)["tasks"]
    assert code == EXIT_OK and (ran["status"], ran["events_stored"]) == ("completed", True)


# ================================================================ L5: strict JSON
def test_l5_agents_log_json_is_json_a_strict_reader_accepts(db):
    create("a")
    task_id = enqueue()
    assert cli("agents", "run-due", "--quiet")[0] == EXIT_OK
    raw(
        db,
        "UPDATE agent_run_events SET data = ? WHERE type = 'model.responded' AND seq = "
        "(SELECT MIN(seq) FROM agent_run_events WHERE type = 'model.responded')",
        '{"provider": "p", "model": "m", "stop_reason": "x", "input_tokens": NaN, '
        '"output_tokens": 1e999}',
    )
    text = ok("agents", "log", task_id, "--json")
    document = strict(text)
    assert isinstance(document, dict)
    responded = next(e for e in document["runs"][0]["events"] if e["type"] == "model.responded")
    assert (responded["data"]["input_tokens"], responded["data"]["output_tokens"]) == (
        "NaN",
        "Infinity",
    )
    assert "(NaN in / Infinity out tokens)" in ok("agents", "log", task_id)
