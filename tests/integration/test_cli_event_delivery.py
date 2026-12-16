"""An event that was not delivered is said, and nothing is run again for it.

Phase 1, B08. ``--events-file`` is a person's record of a run. Before this
repair a path that could not be written lost every event without a word:
the bus counted the failures in a field nobody read, and the command
exited 0. Three things are held here, for ``vanthor run`` and for the
worker:

* A path that can't be written is refused **before anything is started**:
  no model is asked and no task is claimed.
* Events lost **during** a run are reported where a person reads (standard
  error) and where a program reads (the JSON summary), with a count, the
  place and the reason.
* The loss changes nothing about the run: its result stands, a completed
  ``run`` still exits 0 (an exit code that invited a retry would run the
  tool a second time), and a worker's task is recorded as it ended.
"""

from __future__ import annotations

import io
import json
import os
from pathlib import Path

import pytest

from vanthor.cli import main as main_module
from vanthor.cli import worker
from vanthor.cli.main import EXIT_EXECUTION_FAILED, EXIT_OK, EXIT_USAGE, main
from vanthor.observability.events import JsonlSink

OBJECTIVE = "Calculate 25 multiplied by 17"
DISK_FULL = "OSError: No space left on device"


def cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), stdout=out, stderr=err, stdin=io.StringIO())
    return code, out.getvalue(), err.getvalue()


@pytest.fixture(autouse=True)
def db(monkeypatch, tmp_path: Path) -> Path:
    for key in list(os.environ):
        if key.startswith("VANTHOR_") or key == "ANTHROPIC_API_KEY":
            monkeypatch.delenv(key)
    path = tmp_path / "data" / "vanthor.db"
    monkeypatch.setenv("VANTHOR_DB_PATH", str(path))
    return path


def lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.fixture
def disk_fills(monkeypatch):
    """The events file takes its first three events and then fails, as a
    full disk does: the path was fine when the command started."""
    real, taken = JsonlSink.handle, []

    def handle(self, event):
        if len(taken) >= 3:
            raise OSError(28, "No space left on device")
        taken.append(event.type)
        real(self, event)

    monkeypatch.setattr(JsonlSink, "handle", handle)
    return taken


def unwritable(tmp_path: Path, kind: str) -> Path:
    if kind == "a directory":
        path = tmp_path / "events"
        path.mkdir()
        return path
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("a file", encoding="utf-8")
    return blocker / "events.jsonl"


KINDS = ["a directory", "below a file"]


# ================================================================ vanthor run
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("flags", [(), ("--json",), ("--quiet",)])
def test_run_refuses_an_events_file_it_cannot_write_before_anything_starts(
    tmp_path, monkeypatch, db, kind, flags
):
    path = unwritable(tmp_path, kind)

    def never(*_args, **_kwargs):
        pytest.fail("a provider was built for a run that must not start")

    monkeypatch.setattr(main_module, "build_provider", never)
    code, out, err = cli("run", OBJECTIVE, "--events-file", str(path), "--save", *flags)
    assert code == EXIT_USAGE
    assert out == ""
    assert "Traceback" not in err
    assert "--events-file" in err and str(path) in err
    assert "nothing was started" in err
    # Nothing was opened for it either: a refused command leaves no database.
    assert not db.exists()


def test_a_run_that_loses_events_says_so_and_keeps_its_result(tmp_path, disk_fills):
    path = tmp_path / "events.jsonl"
    code, out, err = cli("run", OBJECTIVE, "--json", "--events-file", str(path))
    summary = json.loads(out)
    # The run is what it would have been.
    assert code == EXIT_OK
    assert (summary["state"], summary["result"]) == ("completed", "The result is 425.")
    assert (summary["tool_calls"], summary["model_calls"]) == (1, 2)
    # What was written is whole lines, and what was not is counted.
    assert [event["type"] for event in lines(path)] == disk_fills
    assert len(disk_fills) == 3
    (lost,) = summary["events_undelivered"]
    assert lost["sink"] == "events_file" and lost["error"] == DISK_FULL
    assert lost["events"] > 0
    # A person is told too, under --json as under anything else.
    assert f"warning: {lost['events']} event(s) of this run were not written" in err
    assert str(path) in err and "No space left on device" in err
    assert "result stands" in err and "nothing was run again" in err


def test_the_count_of_lost_events_is_exact(tmp_path, monkeypatch):
    """Every event of the run is either a line of the file or counted."""
    path = tmp_path / "events.jsonl"
    assert cli("run", OBJECTIVE, "--quiet", "--events-file", str(path))[0] == EXIT_OK
    total = len(lines(path))
    path.unlink()

    real, taken = JsonlSink.handle, []

    def handle(self, event):
        if len(taken) >= 3:
            raise OSError(28, "No space left on device")
        taken.append(event.type)
        real(self, event)

    monkeypatch.setattr(JsonlSink, "handle", handle)
    code, out, _err = cli("run", OBJECTIVE, "--json", "--events-file", str(path))
    assert code == EXIT_OK
    (lost,) = json.loads(out)["events_undelivered"]
    assert len(lines(path)) == 3 and lost["events"] == total - 3


@pytest.mark.parametrize("flags", [(), ("--quiet",)])
def test_the_warning_is_on_standard_error_and_the_answer_is_untouched(tmp_path, disk_fills, flags):
    path = tmp_path / "events.jsonl"
    code, out, err = cli("run", OBJECTIVE, "--events-file", str(path), *flags)
    assert code == EXIT_OK
    assert out.strip() == "VANTHOR: The result is 425."
    assert "warning:" in err and "were not written to --events-file" in err


def test_a_run_whose_events_all_arrived_says_nothing_about_them(tmp_path):
    path = tmp_path / "events.jsonl"
    code, out, err = cli("run", OBJECTIVE, "--json", "--events-file", str(path))
    assert code == EXIT_OK and err == ""
    assert json.loads(out)["events_undelivered"] == []
    assert lines(path)[-1]["type"] == "execution.completed"
    # And without the option there is nothing that could be lost.
    code, out, err = cli("run", OBJECTIVE, "--json")
    assert json.loads(out)["events_undelivered"] == [] and err == ""


def test_a_failed_run_still_fails_and_still_says_what_was_lost(tmp_path, disk_fills):
    """The loss is reported beside the run's own outcome, never instead."""
    path = tmp_path / "events.jsonl"
    code, out, err = cli(
        "run", "x", "--scenario", "runaway", "--max-iterations", "3", "--json",
        "--events-file", str(path),
    )  # fmt: skip
    summary = json.loads(out)
    assert code == EXIT_EXECUTION_FAILED and summary["state"] == "budget_exhausted"
    assert summary["result"] is None
    (lost,) = summary["events_undelivered"]
    assert lost["events"] > 0 and "were not written to --events-file" in err


# ================================================================ the worker
def create() -> None:
    assert cli("agents", "create", "reporter", "--tool", "calculator", "--yes")[0] == EXIT_OK


def enqueue() -> str:
    code, out, err = cli("agents", "enqueue", "reporter", OBJECTIVE, "--json")
    assert code == EXIT_OK, err
    return str(json.loads(out)["id"])


def stored(task_id: str) -> dict:
    code, out, err = cli("agents", "task", task_id, "--json")
    assert code == EXIT_OK, err
    return dict(json.loads(out))


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("command", [["run-due"], ["work", "--max-rounds", "1"]])
def test_a_worker_refuses_an_events_file_it_cannot_write_before_it_claims(
    tmp_path, monkeypatch, kind, command
):
    create()
    task_id = enqueue()
    path = unwritable(tmp_path, kind)
    monkeypatch.setattr(
        worker, "_start", lambda *a, **kw: pytest.fail("the worker looked for work")
    )
    code, out, err = cli("agents", *command, "--events-file", str(path))
    assert code == EXIT_USAGE and out == ""
    assert "Traceback" not in err and "--events-file" in err and str(path) in err
    assert "nothing was claimed" in err
    task = stored(task_id)
    assert (task["status"], task["attempts"], task["run_count"]) == ("queued", 0, 0)


def test_a_worker_that_loses_events_records_the_task_and_reports_the_loss(tmp_path, disk_fills):
    create()
    task_id = enqueue()
    path = tmp_path / "events.jsonl"
    code, out, err = cli("agents", "run-due", "--json", "--quiet", "--events-file", str(path))
    summary = json.loads(out)
    (entry,) = summary["tasks"]
    # The task is what it would have been, and it is recorded.
    assert (entry["state"], entry["status"], entry["recorded"]) == (
        "completed",
        "completed",
        True,
    )
    task = stored(task_id)
    assert task["status"] == "completed" and "425" in task["result"]
    assert (task["attempts"], task["run_count"]) == (1, 1)
    assert task["runs"][0]["tool_calls"] == 1
    # The loss is in the entry, among the problems, and on standard error.
    assert entry["events_undelivered"] > 0
    (problem,) = summary["problems"]
    assert f"{entry['events_undelivered']} event(s) of task {task_id} were not written" in problem
    assert "--events-file" in problem and "No space left on device" in problem
    assert "is not run again" in problem
    assert problem in " ".join(err.split())
    # The worker did not do everything it was asked to, and says so the way
    # it does for a stored log it could not write: with its exit code.
    assert code == EXIT_EXECUTION_FAILED
    # The database's own log of the run is whole: it is another sink.
    assert entry["events_stored"] is True
    # And the next start finds nothing to do: nothing is run a second time.
    code, out, _err = cli("agents", "run-due", "--json", "--quiet")
    assert code == EXIT_OK and json.loads(out)["tasks"] == []
    assert stored(task_id)["run_count"] == 1


def test_a_worker_whose_events_all_arrived_reports_none_lost(tmp_path):
    create()
    enqueue()
    path = tmp_path / "events.jsonl"
    code, out, _err = cli("agents", "run-due", "--json", "--quiet", "--events-file", str(path))
    summary = json.loads(out)
    assert code == EXIT_OK and summary["problems"] == []
    assert summary["tasks"][0]["events_undelivered"] == 0
    assert lines(path)[-1]["type"] == "execution.completed"
