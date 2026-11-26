"""Scheduling, through the real CLI in separate processes (ADR-0020, slice 2).

The slice 1 gate showed a background agent completing a task a person had
queued. This file shows the same with nobody queuing anything: a person
stores a schedule and goes away, and later processes, with no terminal and
nothing to answer a question, queue the task the schedule owes, run it with
the mock provider, and leave the answer behind.

The processes share one database file and nothing else. Nothing here waits
for a moment of the clock: the schedule is told to fire at the next look
(``--start-now``), and its daily time is put twelve hours away so that no
later firing can come due while the test runs. Where a test waits, it waits
for a condition, with a deadline far beyond what a slow machine needs.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
OBJECTIVE = "Calculate 25 multiplied by 17"
DEADLINE_SECONDS = 180


def far_from_now() -> str:
    """A daily time twelve hours from now, in UTC: not due during a test."""
    return f"daily {datetime.now(UTC) + timedelta(hours=12):%H:%M}"


class Vanthor:
    """The real CLI, each call a new process with no terminal."""

    def __init__(self, tmp_path: Path) -> None:
        self.cwd = tmp_path
        self.env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("VANTHOR_") and key != "ANTHROPIC_API_KEY"
        } | {
            "VANTHOR_DB_PATH": str(tmp_path / "state" / "vanthor.db"),
            "PYTHONPATH": str(REPO / "src"),
            "PYTHONIOENCODING": "utf-8",
        }
        self.started: list[subprocess.Popen[str]] = []

    def start(self, *argv: str, workspace: str = "ops") -> subprocess.Popen[str]:
        process = subprocess.Popen(  # noqa: S603 - a fixed interpreter and test-chosen arguments
            [sys.executable, "-m", "vanthor", *argv],
            env=self.env | {"VANTHOR_WORKSPACE_ID": workspace},
            cwd=self.cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        self.started.append(process)
        return process

    def __call__(self, *argv: str, workspace: str = "ops") -> subprocess.CompletedProcess[str]:
        process = self.start(*argv, workspace=workspace)
        out, err = process.communicate(timeout=DEADLINE_SECONDS)
        return subprocess.CompletedProcess(process.args, process.returncode, out, err)

    def shown(self, *argv: str, workspace: str = "ops") -> dict:
        result = self(*argv, "--json", workspace=workspace)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    def ok(self, *argv: str) -> str:
        result = self(*argv)
        assert result.returncode == 0, result.stderr
        return result.stdout


@pytest.fixture
def vanthor(tmp_path: Path):
    cli = Vanthor(tmp_path)
    yield cli
    for process in cli.started:
        if process.poll() is None:  # a test failed with a worker still looping
            process.kill()
            process.communicate(timeout=DEADLINE_SECONDS)


def test_a_scheduled_agent_fires_and_completes_with_nobody_there(vanthor):
    vanthor.ok("agents", "create", "reporter", "--tool", "calculator", "--max-iterations", "4", "--yes")  # fmt: skip
    when = far_from_now()

    # --- Authorized: a schedule exists only because a person confirmed it.
    #     With no terminal and no --yes, nothing is stored.
    add = ("agents", "schedule", "add", "nightly", "reporter", when, OBJECTIVE, "--start-now")
    refused = vanthor(*add)
    assert refused.returncode == 1 and "no terminal to ask on" in refused.stderr
    assert vanthor.shown("agents", "schedule", "list") == {"schedules": []}
    stored = vanthor(*add, "--yes")
    assert stored.returncode == 0, stored.stderr
    assert "Stored schedule nightly for agent reporter" in stored.stdout

    # --- The person goes away. Nobody queues anything: no `enqueue` is run.
    assert vanthor.shown("agents", "tasks") == {"tasks": []}

    # --- Later, a worker is started as cron would start it: a new process,
    #     no terminal, no session. It queues what the schedule owes, runs
    #     it, and exits.
    worked = vanthor("agents", "run-due")
    assert worked.returncode == 0, worked.stderr
    assert "[APPROVAL]" not in worked.stderr
    (task,) = vanthor.shown("agents", "tasks")["tasks"]
    assert f"{task['id']}  reporter  queued by schedule nightly" in worked.stdout
    assert f"{task['id']}  reporter  completed -> completed" in worked.stdout

    # --- The scheduled task completed, and its answer is there for whoever
    #     looks afterwards, from yet another process.
    done = vanthor.shown("agents", "task", task["id"])
    assert done["status"] == "completed" and "425" in done["result"]
    assert done["schedule"] == "nightly" and done["scheduled_for"] is not None

    # --- Bounded: the run had the agent's stored limits, and one attempt.
    (run,) = done["runs"]
    assert (run["outcome"], run["iterations"], run["tool_calls"]) == ("completed", 2, 1)
    assert done["max_attempts"] == 1
    assert vanthor.shown("agents", "show", "reporter")["config"]["max_iterations"] == 4

    # --- The firing made one task, and makes no second one: other starts of
    #     the worker find nothing owed.
    for _again in range(3):
        again = vanthor("agents", "run-due")
        assert again.returncode == 0 and "Nothing is due" in again.stdout
    assert len(vanthor.shown("agents", "tasks")["tasks"]) == 1
    schedule = vanthor.shown("agents", "schedule", "show", "nightly")
    assert (schedule["tasks_queued"], schedule["last_task"]) == (1, task["id"])
    assert schedule["time_zone"] == "UTC" and schedule["missed"] == "once"

    # --- The v0.4 controls applied, and the whole story is one audit chain:
    #     a person stored the schedule, the schedule queued the task, a
    #     worker ran it under the policy.
    records = vanthor.shown("audit", "list", "--limit", "100")["records"]
    assert [record["type"] for record in records] == [
        "agent.created",
        "schedule.created",
        "task.enqueued",
        "task.claimed",
        "policy.allowed",
        "task.finished",
    ]
    assert records[1]["actor"].startswith("os:") and records[2]["actor"] == "schedule"
    assert records[2]["data"]["schedule"] == "nightly"
    assert OBJECTIVE not in json.dumps(records)
    assert vanthor("audit", "verify").returncode == 0

    # --- Another workspace has no such schedule, and a worker there does nothing.
    assert vanthor.shown("agents", "schedule", "list", workspace="other") == {"schedules": []}
    elsewhere = vanthor("agents", "run-due", workspace="other")
    assert elsewhere.returncode == 0 and "Nothing is due" in elsewhere.stdout


def test_workers_that_start_together_make_one_task_of_one_firing(vanthor):
    """Four real worker processes look at one due schedule at once.

    Whichever of them gets the write lock first queues the task. The others
    find the firing already made. Whatever the order, there is one task, it
    is run once, and nobody fails.
    """
    vanthor.ok("agents", "create", "reporter", "--tool", "calculator", "--yes")
    vanthor.ok(
        "agents", "schedule", "add", "nightly", "reporter", far_from_now(), OBJECTIVE,
        "--start-now", "--yes",
    )  # fmt: skip
    workers = [vanthor.start("agents", "run-due", "--json") for _ in range(4)]
    summaries = []
    for process in workers:
        out, err = process.communicate(timeout=DEADLINE_SECONDS)
        assert process.returncode == 0, err
        summaries.append(json.loads(out))

    fired = [firing for summary in summaries for firing in summary["fired"]]
    ran = [entry for summary in summaries for entry in summary["tasks"]]
    (task,) = vanthor.shown("agents", "tasks")["tasks"]
    assert [firing["task"] for firing in fired] == [task["id"]]
    assert [(entry["task"], entry["status"]) for entry in ran] == [(task["id"], "completed")]
    done = vanthor.shown("agents", "task", task["id"])
    assert done["status"] == "completed" and done["attempts"] == 1 and len(done["runs"]) == 1
    types = [r["type"] for r in vanthor.shown("audit", "list", "--limit", "100")["records"]]
    assert types.count("task.enqueued") == 1 and types.count("task.claimed") == 1
    assert vanthor("audit", "verify").returncode == 0


def test_the_stop_file_holds_a_schedule_without_losing_its_firing(vanthor):
    vanthor.ok("agents", "create", "reporter", "--tool", "calculator", "--yes")
    vanthor.ok(
        "agents", "schedule", "add", "nightly", "reporter", far_from_now(), OBJECTIVE,
        "--start-now", "--yes",
    )  # fmt: skip
    vanthor.ok("stop")
    held = vanthor("agents", "run-due")
    assert held.returncode == 1 and "nothing was claimed" in held.stderr
    assert vanthor.shown("agents", "tasks") == {"tasks": []}
    vanthor.ok("stop", "--clear")
    assert vanthor("agents", "run-due").returncode == 0
    (task,) = vanthor.shown("agents", "tasks")["tasks"]
    assert task["status"] == "completed"


def test_a_looping_worker_runs_what_a_schedule_owes_and_ends_cleanly_on_the_stop_file(vanthor):
    """``agents work`` in a real process, with no terminal.

    It is started before there is anything to do. A schedule is stored while
    it loops, it queues and runs that schedule's task at its next look, and
    ``vanthor stop`` from another process ends it: no traceback, exit code 1,
    nothing left claimed.
    """
    vanthor.ok("agents", "create", "reporter", "--tool", "calculator", "--yes")
    looping = vanthor.start("agents", "work", "--poll", "1", "--quiet")
    vanthor.ok(
        "agents", "schedule", "add", "nightly", "reporter", far_from_now(), OBJECTIVE,
        "--start-now", "--yes",
    )  # fmt: skip

    # Wait for the task to be completed by the loop: a condition, not a time.
    deadline = time.monotonic() + DEADLINE_SECONDS
    completed: list[dict] = []
    while not completed and time.monotonic() < deadline:
        assert looping.poll() is None, looping.communicate()
        completed = [
            task
            for task in vanthor.shown("agents", "tasks")["tasks"]
            if task["status"] == "completed"
        ]
        if not completed:
            time.sleep(0.2)
    assert len(completed) == 1 and completed[0]["schedule"] == "nightly"

    vanthor.ok("stop")
    out, err = looping.communicate(timeout=DEADLINE_SECONDS)
    assert looping.returncode == 1, err
    assert "Traceback" not in err
    # Whichever noticed the stop file first, the wait or the next look.
    assert "the stop file" in err and ("the worker stopped" in err or "nothing was claimed" in err)
    lines = out.splitlines()
    assert f"{completed[0]['id']}  reporter  completed -> completed" in lines
    assert lines[-1].startswith("Worker wrk_") and "ended (stopped) after" in lines[-1]

    # It left nothing behind: one task, completed, none claimed, and the
    # schedule owes nothing more today.
    (task,) = vanthor.shown("agents", "tasks")["tasks"]
    assert task["status"] == "completed" and task["worker"] is None
    vanthor.ok("stop", "--clear")
    assert "Nothing is due" in vanthor.ok("agents", "run-due")
    assert vanthor("audit", "verify").returncode == 0
