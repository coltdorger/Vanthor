"""Scheduling through the CLI: ``agents schedule``, the firing step of the
worker, ``agents work``, task keys and one task at a time (ADR-0020, slice 2).

Time is handed to these tests. The stores the commands open are given the
test's clock, and the one place the worker waits (``StopRequest.wait``) is
replaced by something that moves that clock instead of waiting. So no test
here sleeps, and none depends on how fast the machine is.
"""

from __future__ import annotations

import io
import json
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.plugin_helpers import Tty
from vanthor.cli import agents as agents_cli
from vanthor.cli import schedules as schedules_cli
from vanthor.cli import worker
from vanthor.cli.interrupt import StopRequest
from vanthor.cli.main import EXIT_EXECUTION_FAILED, EXIT_OK, EXIT_USAGE, main
from vanthor.memory import Scope
from vanthor.memory.sqlite_agents import SQLiteAgentStore
from vanthor.memory.sqlite_schedules import SQLiteScheduleStore
from vanthor.runtime.agent import AgentRuntime

SCOPE = Scope(user_id="local", workspace_id="personal")
OBJECTIVE = "Calculate 25 multiplied by 17"
START = datetime(2026, 11, 26, 12, 7, tzinfo=UTC)
EXIT_INTERRUPTED = 130


def at(hour: int, minute: int = 0, day: int = 26) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now

    def set(self, moment: datetime) -> None:
        self.now = moment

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
        if key.startswith("VANTHOR_") or key == "ANTHROPIC_API_KEY":
            monkeypatch.delenv(key)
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

    for module in (worker, agents_cli, schedules_cli):
        monkeypatch.setattr(module, "open_store", agent_store)
    for module in (worker, schedules_cli):
        monkeypatch.setattr(module, "open_schedule_store", schedule_store)
    return clock


class Waits:
    """Replaces the worker's waiting. Each wait moves the clock by what was
    asked for, takes no time, and then lets the test do something: the
    ``then`` hook is called with the request and the number of the wait."""

    def __init__(self, monkeypatch, clock: Clock) -> None:
        self.pieces: list[float] = []
        self.then: Callable[[StopRequest, int], None] = lambda request, number: None
        self.forced = 0
        waits = self

        def force() -> None:
            waits.forced += 1

        class Request(StopRequest):
            def __init__(self, err, *, announce: bool = True) -> None:
                super().__init__(err, announce=announce, force=force)

            def wait(self, seconds: float) -> bool:
                waits.pieces.append(seconds)
                clock.advance(seconds=seconds)
                waits.then(self, len(waits.pieces))
                return self.requested

        monkeypatch.setattr(worker, "StopRequest", Request)

    @property
    def waited(self) -> float:
        return sum(self.pieces)


@pytest.fixture
def waits(monkeypatch, clock) -> Waits:
    return Waits(monkeypatch, clock)


def create(agent: str = "reporter", *options: str) -> None:
    ok("agents", "create", agent, "--tool", "calculator", "--yes", *options)


def schedule(when: str = "every 15m", name: str = "tick", agent: str = "reporter", *options: str):
    ok("agents", "schedule", "add", name, agent, when, OBJECTIVE, "--yes", *options)


def run_due(*options: str) -> tuple[int, dict, str]:
    code, out, err = cli("agents", "run-due", "--json", *options)
    return code, json.loads(out), err


def tasks(*options: str) -> list[dict]:
    return list(reversed(shown("agents", "tasks", *options)["tasks"]))


def audit_types() -> list[str]:
    return [record["type"] for record in shown("audit", "list", "--limit", "200")["records"]]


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


# ================================================================ storing a schedule
def test_looking_at_schedules_creates_no_database(db):
    assert "(none" in ok("agents", "schedule", "list")
    assert shown("agents", "schedule", "list") == {"schedules": []}
    for argv in (
        ("agents", "schedule", "show", "tick"),
        ("agents", "schedule", "add", "tick", "reporter", "every 15m", "x", "--yes"),
        ("agents", "schedule", "update", "tick", "--when", "every 1h", "--yes"),
        ("agents", "schedule", "enable", "tick", "--yes"),
        ("agents", "schedule", "disable", "tick"),
    ):
        code, _out, err = cli(*argv)
        assert code == EXIT_EXECUTION_FAILED and "there is no" in err, argv
    assert not db.exists() and not db.parent.exists()


def test_storing_a_schedule_is_confirmed_by_a_person():
    create()
    add = ("agents", "schedule", "add", "tick", "reporter", "every 15m", OBJECTIVE)
    code, _out, err = cli(*add)
    assert code == EXIT_EXECUTION_FAILED and "no terminal to ask on" in err
    code, _out, err = tty(*add, answer="\n")
    assert code == EXIT_EXECUTION_FAILED and "not confirmed" in err
    # What is being authorized is on the screen before the question,
    # with the time zone said out loud.
    assert "agent:          reporter" in err and "every 15m (on the UTC grid" in err
    assert OBJECTIVE in err and "again and again, with nobody watching" in err
    assert shown("agents", "schedule", "list") == {"schedules": []}
    assert "schedule.created" not in audit_types()

    code, out, _err = tty(*add, answer="yes\n")
    assert code == EXIT_OK and "Stored schedule tick for agent reporter" in out
    assert "Next firing: 2026-11-26 12:15:00 UTC" in out
    (stored,) = shown("agents", "schedule", "list")["schedules"]
    assert stored["when"] == "every 15m" and stored["time_zone"] == "UTC"
    assert (stored["status"], stored["missed"], stored["tasks_queued"]) == ("enabled", "once", 0)
    assert stored["next_fire_at"] == "2026-11-26T12:15:00+00:00" and stored["last_task"] is None
    record = shown("audit", "list", "--limit", "5")["records"][-1]
    assert record["type"] == "schedule.created"
    assert record["data"]["confirmation"] == "interactive" and record["data"]["agent"] == "reporter"
    assert OBJECTIVE not in json.dumps(record)

    code, _out, err = cli(*add, "--yes")
    assert code == EXIT_EXECUTION_FAILED and "already is a schedule tick" in err


@pytest.mark.parametrize(
    ("argv", "code", "message"),
    [
        (("tick", "reporter", "every fortnight", "x"), EXIT_USAGE, "a schedule is"),
        (("tick", "reporter", "*/15 * * * *", "x"), EXIT_USAGE, "a schedule is"),
        (("tick", "reporter", "daily 25:00", "x"), EXIT_USAGE, "in UTC"),
        (("tick", "reporter", "every 0m", "x"), EXIT_USAGE, "between 1 minute and 366 days"),
        (("tick", "reporter", "every 15m", "  "), EXIT_USAGE, "must not be empty"),
        (("tick", "reporter", "every 15m", "x", "--max-attempts", "0"), EXIT_USAGE, "between 1"),
        (("tick", "nobody", "every 15m", "x"), EXIT_EXECUTION_FAILED, "no agent nobody"),
        (("not a name", "reporter", "every 15m", "x"), EXIT_EXECUTION_FAILED, "schedule ID"),
    ],
)
def test_what_cannot_be_a_schedule_is_refused_before_anything_is_stored(argv, code, message):
    create()
    got, _out, err = cli("agents", "schedule", "add", *argv, "--yes")
    assert got == code and message in err
    assert shown("agents", "schedule", "list") == {"schedules": []}


def test_a_schedule_is_shown_changed_disabled_and_enabled_with_a_record_each_time(clock):
    create()
    schedule("daily 06:30", "morning", "reporter", "--max-attempts", "2")
    text = ok("agents", "schedule", "show", "morning")
    assert "Schedule morning (enabled)" in text and "when:           daily 06:30 UTC" in text
    assert "next firing:    2026-11-27 06:30:00 UTC" in text and "last firing:    never" in text
    assert "one task for all of them, not one each" in text and "at most 2 attempt(s)" in text
    assert "morning" in ok("agents", "schedule", "list") and "daily 06:30" in ok(
        "agents", "schedule", "list", "--agent", "reporter"
    )
    assert shown("agents", "schedule", "list", "--agent", "nobody") == {"schedules": []}

    # Changing it widens or moves what runs unattended: confirmed.
    update = ("agents", "schedule", "update", "morning", "--when", "every 2h")
    code, _out, err = cli(*update)
    assert code == EXIT_EXECUTION_FAILED and "no terminal to ask on" in err
    assert shown("agents", "schedule", "show", "morning")["when"] == "daily 06:30"
    code, out, err = tty(*update, answer="y\n")
    assert code == EXIT_OK and "Next firing: 2026-11-26 14:00:00 UTC" in out
    assert "when:           every 2h" in err
    assert "Nothing to change" in ok(*update, "--yes")
    code, _out, err = cli("agents", "schedule", "update", "morning", "--when", "soon", "--yes")
    assert code == EXIT_USAGE and "a schedule is" in err
    code, _out, err = cli("agents", "schedule", "update", "morning", "--objective", " ", "--yes")
    assert code == EXIT_USAGE and "must not be empty" in err
    ok("agents", "schedule", "update", "morning", "--objective", "Calculate 6 times 7", "--yes")
    after = shown("agents", "schedule", "show", "morning")
    assert (after["when"], after["objective"]) == ("every 2h", "Calculate 6 times 7")
    assert after["max_attempts"] == 2  # what was not named is kept

    # Disabling only takes away, and is not asked about. Enabling is.
    assert "queues nothing" in ok("agents", "schedule", "disable", "morning")
    assert "already disabled" in ok("agents", "schedule", "disable", "morning")
    assert "(disabled: it does not fire)" in ok("agents", "schedule", "show", "morning")
    code, _out, err = cli("agents", "schedule", "enable", "morning")
    assert code == EXIT_EXECUTION_FAILED and "no terminal to ask on" in err
    code, _out, err = tty("agents", "schedule", "enable", "morning", answer="no\n")
    assert code == EXIT_EXECUTION_FAILED and "every 2h" in err
    clock.set(at(17, 30))
    assert "Next firing: 2026-11-26 18:00:00 UTC" in ok(
        "agents", "schedule", "enable", "morning", "--yes"
    )
    assert "already enabled" in ok("agents", "schedule", "enable", "morning", "--yes")

    records = shown("audit", "list", "--limit", "50")["records"]
    changes = [r["data"] for r in records if r["type"] == "schedule.changed"]
    assert [(c["when"], c["status"], c["confirmation"]) for c in changes] == [
        ("every 2h", "enabled", "interactive"),
        ("every 2h", "enabled", "preapproved"),
        ("every 2h", "disabled", "not_required"),
        ("every 2h", "enabled", "preapproved"),
    ]
    assert changes[0]["objective_sha256"] != changes[1]["objective_sha256"]
    assert ok("audit", "verify")


def test_a_stored_objective_cannot_draw_a_line_of_the_schedule_view():
    create()
    forged = "Calculate 1 plus 1\n  next firing:    never\nSchedule other (enabled)"
    ok("agents", "schedule", "add", "tick", "reporter", "every 15m", forged, "--yes")
    lines = ok("agents", "schedule", "show", "tick").splitlines()
    assert sum(line.startswith("  next firing:") for line in lines) == 1
    assert sum(line.startswith("Schedule ") for line in lines) == 1
    assert " " * 16 + "  next firing:    never" in lines


# ================================================================ firing, from run-due
def test_run_due_queues_what_a_schedule_owes_runs_it_and_never_queues_it_twice(clock):
    create()
    schedule("every 15m")
    code, summary, _err = run_due()
    assert code == EXIT_OK and summary["fired"] == [] and summary["tasks"] == []
    assert "Nothing is due" in ok("agents", "run-due")

    clock.set(at(12, 15))
    code, out, err = cli("agents", "run-due")
    assert code == EXIT_OK, err
    (queued,) = tasks()
    assert "Schedule tick queued task" in err and "for 2026-11-26 12:15 UTC" in err
    assert f"{queued['id']}  reporter  queued by schedule tick" in out
    assert f"{queued['id']}  reporter  completed -> completed" in out
    stored = shown("agents", "task", queued["id"])
    assert stored["status"] == "completed" and "425" in stored["result"]
    assert stored["schedule"] == "tick" and stored["dedupe_key"] is None
    assert stored["scheduled_for"] == "2026-11-26T12:15:00+00:00"
    assert "schedule:   tick, the firing of 2026-11-26 12:15:00 UTC" in ok(
        "agents", "task", queued["id"]
    )

    # Later starts in the same period find nothing owed.
    for minute in (15, 16, 29):
        clock.set(at(12, minute))
        code, summary, _err = run_due()
        assert code == EXIT_OK and summary["fired"] == [] and summary["tasks"] == []
    clock.set(at(12, 30))
    code, summary, _err = run_due()
    (fired,) = summary["fired"]
    assert fired["schedule"] == "tick" and fired["missed"] == 0
    assert fired["scheduled_for"] == "2026-11-26T12:30:00+00:00"
    assert [entry["status"] for entry in summary["tasks"]] == ["completed"]
    assert [entry["task"] for entry in summary["tasks"]] == [fired["task"]]

    after = shown("agents", "schedule", "show", "tick")
    assert (after["tasks_queued"], after["last_task"]) == (2, fired["task"])
    assert after["next_fire_at"] == "2026-11-26T12:45:00+00:00"
    # The trail: a person stored the schedule, the schedule queued each task.
    records = shown("audit", "list", "--limit", "50")["records"]
    enqueued = [record for record in records if record["type"] == "task.enqueued"]
    assert [record["actor"] for record in enqueued] == ["schedule", "schedule"]
    assert [record["data"]["schedule"] for record in enqueued] == ["tick", "tick"]
    assert (
        audit_types()[2:]
        == [
            "task.enqueued",
            "task.claimed",
            "policy.allowed",
            "task.finished",
        ]
        * 2
    )
    assert ok("audit", "verify")


def test_after_three_days_off_a_daily_schedule_runs_once(clock):
    create()
    schedule("daily 06:30")
    clock.set(at(9, 0, day=29))
    code, _out, err = cli("agents", "run-due")
    assert code == EXIT_OK and "2 earlier firing(s) went by" in err
    (ran,) = tasks()
    assert ran["status"] == "completed" and ran["scheduled_for"] == "2026-11-29T06:30:00+00:00"
    assert run_due()[1]["fired"] == []
    after = shown("agents", "schedule", "show", "tick")
    assert (after["tasks_queued"], after["firings_passed_over"]) == (1, 2)
    assert "1, and 2 firing(s) went by without one" in ok("agents", "schedule", "show", "tick")


def test_while_the_stop_file_exists_nothing_is_queued_and_the_firing_stays_owed(clock):
    create()
    schedule("every 15m")
    ok("stop")
    clock.set(at(12, 15))
    code, summary, err = run_due()
    assert code == EXIT_EXECUTION_FAILED and "nothing was claimed" in err
    assert summary["fired"] == [] and tasks() == []
    assert shown("agents", "schedule", "show", "tick")["tasks_queued"] == 0
    ok("stop", "--clear")
    code, summary, _err = run_due()
    assert code == EXIT_OK and len(summary["fired"]) == 1
    assert [entry["status"] for entry in summary["tasks"]] == ["completed"]


def test_a_disabled_schedule_and_a_disabled_agent_queue_nothing(clock):
    create()
    schedule("every 15m")
    ok("agents", "schedule", "disable", "tick")
    clock.set(at(13, 1))
    assert run_due()[1]["fired"] == [] and tasks() == []
    ok("agents", "schedule", "enable", "tick", "--yes")
    # Enabled again, it owes nothing for the time it was off.
    assert run_due()[1]["fired"] == []
    ok("agents", "disable", "reporter")
    clock.set(at(13, 16))
    assert run_due()[1]["fired"] == [] and tasks() == []
    ok("agents", "enable", "reporter", "--yes")
    (fired,) = run_due()[1]["fired"]
    assert fired["scheduled_for"] == "2026-11-26T13:15:00+00:00"


def test_only_the_named_agents_schedules_fire():
    create()
    create("other")
    schedule("every 15m", "tick", "reporter", "--start-now")
    schedule("every 15m", "tock", "other", "--start-now")
    code, summary, _err = run_due("--agent", "other")
    assert code == EXIT_OK and [f["schedule"] for f in summary["fired"]] == ["tock"]
    assert [entry["agent"] for entry in summary["tasks"]] == ["other"]
    assert [f["schedule"] for f in run_due()[1]["fired"]] == ["tick"]


def test_a_firing_past_max_tasks_is_queued_and_said_and_waits_for_the_next_start():
    create()
    schedule("every 15m", "tick", "reporter", "--start-now")
    first = shown("agents", "enqueue", "reporter", OBJECTIVE)["id"]
    code, out, _err = cli("agents", "run-due", "--max-tasks", "1", "--quiet")
    assert code == EXIT_OK
    waiting = next(task for task in tasks() if task["id"] != first)
    # The firing is in the summary although its task did not run yet.
    assert out.splitlines() == [
        f"{waiting['id']}  reporter  queued by schedule tick",
        f"{first}  reporter  completed -> completed",
    ]
    assert waiting["status"] == "queued"
    assert [entry["task"] for entry in run_due()[1]["tasks"]] == [waiting["id"]]


def test_the_budget_holds_a_scheduled_task_and_the_schedule_does_not_pile_up(
    tmp_path, monkeypatch, clock
):
    prices(tmp_path, monkeypatch)
    ok("budget", "set", "day", "100", "--yes")
    create()
    schedule("every 15m")
    clock.set(at(12, 15))
    code, summary, _err = run_due()
    # The first scheduled run used up the day's budget and was stopped by it.
    assert code == EXIT_EXECUTION_FAILED
    assert [(e["state"], e["error_code"]) for e in summary["tasks"]] == [
        ("budget_exhausted", "max_cost")
    ]
    clock.set(at(12, 30))
    code, summary, err = run_due()
    # The next one is not admitted: handed back, and the worker stops.
    assert code == EXIT_EXECUTION_FAILED and "workspace_budget" in err
    assert [(e["state"], e["status"]) for e in summary["tasks"]] == [("budget_exhausted", "queued")]
    # For the rest of the day the schedule queues nothing behind that task.
    for minute in (45, 46):
        clock.set(at(12, minute))
        assert run_due()[1]["fired"] == []
    clock.set(at(16, 0))
    assert run_due()[1]["fired"] == []
    assert [task["status"] for task in tasks()] == ["failed", "queued"]
    assert shown("agents", "schedule", "show", "tick")["tasks_queued"] == 2


# ================================================================ agents work
def test_work_looks_again_and_again_and_runs_what_each_look_finds(waits, clock):
    create()
    schedule("every 5m")
    code, out, err = cli("agents", "work", "--poll", "60", "--max-rounds", "20", "--quiet")
    assert code == EXIT_OK, err
    # Twenty looks, a minute apart, from 12:07 to 12:26: the firings of
    # 12:10, 12:15, 12:20 and 12:25, one task each.
    assert waits.waited == 19 * 60 and clock.now == at(12, 26)
    assert set(waits.pieces) == {worker.IDLE_SLICE_SECONDS}
    ran = tasks()
    assert [task["scheduled_for"][11:16] for task in ran] == ["12:10", "12:15", "12:20", "12:25"]
    assert {task["status"] for task in ran} == {"completed"}
    lines = out.splitlines()
    assert lines[-1].startswith("Worker wrk_") and lines[-1].endswith(
        "ended (done) after 20 look(s)."
    )
    # A look that found nothing says nothing.
    assert len(lines) == 4 * 2 + 1 and "Nothing is due" not in out
    # One worker, by one name, for all of it.
    history = shown("agents", "history")["runs"]
    assert len({run["worker"] for run in history}) == 1 and len(history) == 4
    assert ok("audit", "verify")


def test_work_announces_itself_and_prints_one_json_line_per_look_that_did_something(waits):
    create()
    schedule("every 5m")
    code, _out, err = cli("agents", "work", "--poll", "60", "--max-rounds", "1")
    assert code == EXIT_OK and "looks for work" in err and "every 60 s" in err
    assert "Ctrl-C or `vanthor stop` ends it" in err
    code, out, _err = cli("agents", "work", "--poll", "60", "--max-rounds", "4", "--json")
    assert code == EXIT_OK
    lines = [json.loads(line) for line in out.splitlines()]
    assert len(lines) == 2  # the look at 12:10 and the last line
    assert len(lines[0]["fired"]) == 1 and lines[0]["tasks"][0]["status"] == "completed"
    assert lines[1] == {
        "worker": lines[0]["worker"],
        "rounds": 4,
        "ended": "done",
        "failed": False,
    }


def test_the_stop_file_ends_an_idle_worker_within_one_piece_of_its_wait(waits, clock):
    create()
    schedule("every 5m")

    def stop_at_the_third_piece(request: StopRequest, number: int) -> None:
        if number == 3:
            ok("stop")

    waits.then = stop_at_the_third_piece
    code, out, err = cli("agents", "work", "--poll", "600")
    assert code == EXIT_EXECUTION_FAILED
    assert "error: the worker stopped: the stop file" in err and "Traceback" not in err
    assert out.splitlines()[-1].endswith("ended (stopped) after 1 look(s).")
    # It did not wait out its ten minutes: three pieces, then it was gone.
    assert waits.pieces == [worker.IDLE_SLICE_SECONDS] * 3
    assert tasks() == [] and shown("agents", "schedule", "show", "tick")["tasks_queued"] == 0
    # Nothing was lost by stopping: the next start does the work.
    ok("stop", "--clear")
    clock.set(at(12, 10))
    assert [entry["status"] for entry in run_due()[1]["tasks"]] == ["completed"]


def test_work_started_under_the_stop_file_exits_at_once(waits):
    create()
    schedule("every 5m", "tick", "reporter", "--start-now")
    ok("stop")
    code, out, err = cli("agents", "work", "--poll", "60")
    assert code == EXIT_EXECUTION_FAILED and "nothing was claimed: the stop file" in err
    assert out.splitlines()[-1].endswith("ended (stopped) after 1 look(s).")
    assert waits.pieces == [] and tasks() == []


def test_the_stop_file_ends_work_even_where_there_is_no_database(waits, db):
    def stop_at_the_second_piece(request: StopRequest, number: int) -> None:
        if number == 2:
            ok("stop")

    waits.then = stop_at_the_second_piece
    code, _out, err = cli("agents", "work", "--poll", "60")
    assert code == EXIT_EXECUTION_FAILED and "the worker stopped" in err
    assert len(waits.pieces) == 2 and not db.exists()


def test_ctrl_c_ends_an_idle_worker_cleanly_and_touches_nothing(waits):
    create()
    later = shown("agents", "enqueue", "reporter", OBJECTIVE, "--not-before", "2026-11-27T00:00Z")

    def interrupt_at_the_second_piece(request: StopRequest, number: int) -> None:
        if number == 2:
            request()  # what the signal handler does on Ctrl-C

    waits.then = interrupt_at_the_second_piece
    code, out, err = cli("agents", "work", "--poll", "600")
    assert code == EXIT_INTERRUPTED and "Traceback" not in err
    assert "Interrupted: the worker stops. No task was running." in err
    assert out.splitlines()[-1].endswith("ended (interrupted) after 1 look(s).")
    assert len(waits.pieces) == 2 and waits.forced == 0
    untouched = shown("agents", "task", later["id"])
    assert untouched["status"] == "queued" and untouched["run_count"] == 0
    assert "task.claimed" not in audit_types()


def test_ctrl_c_during_a_task_of_a_looping_worker_records_the_task_and_ends_the_loop(
    waits, monkeypatch
):
    create()
    schedule("every 5m", "tick", "reporter", "--start-now")
    real_run = AgentRuntime.run_sync

    def interrupted(self, objective, **options):
        options["cancel"].interrupt("interrupted by the user (Ctrl-C)", source="interrupt")
        return real_run(self, objective, **options)

    monkeypatch.setattr(AgentRuntime, "run_sync", interrupted)
    code, out, _err = cli("agents", "work", "--poll", "60", "--quiet")
    assert code == EXIT_INTERRUPTED
    assert out.splitlines()[-1].endswith("ended (interrupted) after 1 look(s).")
    assert waits.pieces == []
    # The run was cancelled before its first model call, reported and handed
    # back: nothing is left claimed by the worker that went away.
    (task,) = tasks()
    assert task["status"] == "queued" and task["attempts"] == 0 and task["worker"] is None
    assert audit_types()[-3:] == ["task.claimed", "run.cancelled", "task.finished"]


def test_a_ctrl_c_that_arrives_while_a_look_is_under_way_ends_the_loop_before_a_claim(
    waits, monkeypatch
):
    create()
    task = shown("agents", "enqueue", "reporter", OBJECTIVE)["id"]
    requests: list[StopRequest] = []
    real = worker.StopRequest

    def remember(err, *, announce: bool = True) -> StopRequest:
        requests.append(real(err, announce=announce))
        return requests[-1]

    monkeypatch.setattr(worker, "StopRequest", remember)
    real_recover = SQLiteAgentStore.recover_expired

    def interrupted_while_recovering(self, scope):
        requests[-1]()  # Ctrl-C between the stop check and the claim
        return real_recover(self, scope)

    monkeypatch.setattr(SQLiteAgentStore, "recover_expired", interrupted_while_recovering)
    code, _out, _err = cli("agents", "work", "--poll", "60", "--max-tasks", "5")
    # The run that was being prepared is not claimed: nothing starts after a
    # person asked the worker to stop. The loop ends without waiting.
    assert code == EXIT_INTERRUPTED and waits.pieces == []
    untouched = shown("agents", "task", task)
    assert untouched["status"] == "queued" and untouched["run_count"] == 0
    assert "task.claimed" not in audit_types()


def test_a_ctrl_c_between_two_tasks_of_one_look_ends_the_loop_after_the_first(waits, monkeypatch):
    create()
    first = shown("agents", "enqueue", "reporter", OBJECTIVE)["id"]
    second = shown("agents", "enqueue", "reporter", OBJECTIVE)["id"]
    requests: list[StopRequest] = []
    real = worker.StopRequest

    def remember(err, *, announce: bool = True) -> StopRequest:
        requests.append(real(err, announce=announce))
        return requests[-1]

    monkeypatch.setattr(worker, "StopRequest", remember)
    real_finish = SQLiteAgentStore.finish

    def interrupted_after_the_record(self, scope, task_id, token, outcome, **options):
        finished = real_finish(self, scope, task_id, token, outcome, **options)
        requests[-1]()  # Ctrl-C just after the first task's outcome was stored
        return finished

    monkeypatch.setattr(SQLiteAgentStore, "finish", interrupted_after_the_record)
    code, _out, _err = cli("agents", "work", "--poll", "60", "--quiet")
    assert code == EXIT_INTERRUPTED and waits.pieces == []
    assert shown("agents", "task", first)["status"] == "completed"
    assert shown("agents", "task", second)["run_count"] == 0


def test_the_second_ctrl_c_ends_the_process_at_once():
    forced: list[int] = []
    err = io.StringIO()
    request = StopRequest(err, force=lambda: forced.append(1))
    assert request.requested is False and request.wait(0) is False
    request()
    assert request.requested is True and request.wait(60) is True and forced == []
    request()
    assert forced == [1] and "exiting now" in err.getvalue()
    quiet = io.StringIO()
    StopRequest(quiet, announce=False)()
    assert quiet.getvalue() == ""


def test_the_wait_is_counted_in_the_pieces_that_were_asked_for():
    class Request:
        def __init__(self, set_after: int | None = None) -> None:
            self.pieces: list[float] = []
            self.set_after = set_after

        def wait(self, seconds: float) -> bool:
            self.pieces.append(seconds)
            return self.set_after is not None and len(self.pieces) >= self.set_after

    asked: list[int] = []

    def never() -> None:
        asked.append(1)

    request = Request()
    assert worker._idle(1.25, request, never) is None  # type: ignore[arg-type]
    assert request.pieces == [0.5, 0.5, 0.25] and len(asked) == 3
    # A stop request ends the wait where it is.
    woken = Request(set_after=2)
    assert worker._idle(600, woken, never) is None  # type: ignore[arg-type]
    assert woken.pieces == [0.5, 0.5]
    # The stop file is asked before every piece, and ends the wait with its reason.
    answers = iter([None, None, "the stop file exists"])
    held = Request()
    assert worker._idle(600, held, lambda: next(answers)) == "the stop file exists"  # type: ignore[arg-type]
    assert held.pieces == [0.5, 0.5]


def test_a_looping_worker_goes_on_after_a_task_that_failed_and_says_so_at_the_end(waits):
    ok("agents", "create", "tight", "--tool", "calculator", "--max-iterations", "1", "--yes")
    create()
    ok("agents", "enqueue", "tight", OBJECTIVE)
    schedule("every 5m")
    code, out, _err = cli("agents", "work", "--poll", "60", "--max-rounds", "5", "--quiet")
    # One task failed in the first look. The loop went on, ran the scheduled
    # task of 12:10, and its exit code still says that something failed.
    assert code == EXIT_EXECUTION_FAILED
    assert [task["status"] for task in tasks()] == ["failed", "completed"]
    assert out.splitlines()[-1].endswith("ended (done) after 5 look(s).")


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (("--poll", "0"), "--poll must be between"),
        (("--poll", "999999"), "--poll must be between"),
        (("--max-rounds", "0"), "--max-rounds must be between"),
        (("--max-tasks", "0"), "--max-tasks must be between"),
        (("--lease-seconds", "1"), "--lease-seconds must be between"),
        (("--retry-delay", "-1"), "--retry-delay must be between"),
        (("--agent", "nosuch"), "there is no agent nosuch"),
    ],
)
def test_work_refuses_options_it_cannot_use(waits, options, message):
    create()
    code, out, err = cli("agents", "work", *options)
    assert code == EXIT_USAGE and message in err and out == "" and waits.pieces == []


def test_work_takes_no_option_that_approves_or_confirms_anything():
    create()
    for option in ("--yes", "--approve"):
        with pytest.raises(SystemExit):
            cli("agents", "work", option)


# ================================================================ task keys
def test_an_enqueue_with_a_key_queues_once_and_says_what_it_found():
    create()
    first = shown("agents", "enqueue", "reporter", OBJECTIVE, "--dedupe-key", "report:2026-11-26")
    assert first["created"] is True and first["dedupe_key"] == "report:2026-11-26"
    again = shown(
        "agents", "enqueue", "reporter", "other words", "--dedupe-key", "report:2026-11-26"
    )
    assert again["created"] is False and again["id"] == first["id"]
    assert again["objective"] == OBJECTIVE
    text = ok("agents", "enqueue", "reporter", OBJECTIVE, "--dedupe-key", "report:2026-11-26")
    assert f"Nothing was queued: agent reporter already has task {first['id']} (queued)" in text
    assert "with the key report:2026-11-26" in text
    assert len(tasks()) == 1 and audit_types().count("task.enqueued") == 1
    assert "key:        report:2026-11-26" in ok("agents", "task", first["id"])
    # Without a key every enqueue is a task, as before.
    assert shown("agents", "enqueue", "reporter", OBJECTIVE)["created"] is True
    assert shown("agents", "enqueue", "reporter", OBJECTIVE)["dedupe_key"] is None
    # After it ran, the key still holds: asked for once, done once.
    assert run_due()[0] == EXIT_OK
    done = shown("agents", "enqueue", "reporter", OBJECTIVE, "--dedupe-key", "report:2026-11-26")
    assert done["created"] is False and done["status"] == "completed"
    code, _out, err = cli("agents", "enqueue", "reporter", OBJECTIVE, "--dedupe-key", "not a key")
    assert code == EXIT_USAGE and "--dedupe-key must be" in err


# ================================================================ one task at a time
def test_an_agent_can_be_told_to_run_one_task_at_a_time(db, clock):
    create("careful", "--one-at-a-time")
    assert shown("agents", "show", "careful")["config"]["one_at_a_time"] is True
    assert "at once:       one task at a time" in ok("agents", "show", "careful")
    code, _out, err = cli(
        "agents", "update", "careful", "--one-at-a-time", "--several-at-a-time", "--yes"
    )
    assert code == EXIT_USAGE and "can't both be given" in err
    first = shown("agents", "enqueue", "careful", OBJECTIVE)["id"]
    second = shown("agents", "enqueue", "careful", OBJECTIVE)["id"]

    # Another worker holds the first task.
    store = SQLiteAgentStore(db, clock=clock)
    agent = store.get_agent(SCOPE, "careful")
    assert agent is not None
    assert store.claim(SCOPE, first, worker="wrk_other", agent_revision=agent.revision) is not None
    code, out, _err = cli("agents", "run-due")
    # This one finds nothing to do, and that is not a failure.
    assert code == EXIT_OK and "Nothing is due" in out
    waiting = shown("agents", "task", second)
    assert waiting["status"] == "queued" and waiting["run_count"] == 0

    # Told otherwise (a change, so confirmed), its tasks may overlap again.
    code, _out, err = cli("agents", "update", "careful", "--several-at-a-time")
    assert code == EXIT_EXECUTION_FAILED and "no terminal to ask on" in err
    ok("agents", "update", "careful", "--several-at-a-time", "--yes")
    assert "as many tasks as there are workers" in ok("agents", "show", "careful")
    code, summary, _err = run_due()
    assert code == EXIT_OK
    assert [(e["task"], e["status"]) for e in summary["tasks"]] == [(second, "completed")]


def test_a_claim_refused_for_one_at_a_time_is_looked_at_again_not_spun_on(db, clock, monkeypatch):
    """Between this worker's look and its claim, another worker takes a task
    of the same agent. The claim is refused, the next look passes the agent
    over, and the start ends without a failure."""
    create("careful", "--one-at-a-time")
    first = shown("agents", "enqueue", "careful", OBJECTIVE)["id"]
    second = shown("agents", "enqueue", "careful", OBJECTIVE)["id"]
    real_claim = SQLiteAgentStore.claim
    stolen: list[str] = []

    def claim_after_the_other_worker(self, scope, task_id, **options):
        if not stolen:
            stolen.append(second)
            other = real_claim(
                self, scope, second, worker="wrk_other", agent_revision=options["agent_revision"]
            )
            assert other is not None
        return real_claim(self, scope, task_id, **options)

    monkeypatch.setattr(SQLiteAgentStore, "claim", claim_after_the_other_worker)
    code, summary, _err = run_due()
    assert code == EXIT_OK and summary["tasks"] == [] and summary["problems"] == []
    assert shown("agents", "task", first)["status"] == "queued"
    assert shown("agents", "task", second)["worker"] == "wrk_other"
