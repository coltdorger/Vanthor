"""Which sink lost how many events, and why (Phase 1, B08)."""

from __future__ import annotations

import os
import sys

import pytest

from vanthor.observability.events import (
    Event,
    EventBus,
    EventType,
    JsonlSink,
    MemorySink,
    event_file_problem,
)


# A sink that fails must not break a run, so the bus swallows its error.
# Swallowed is not the same as unknown: the bus says afterwards which sink
# lost how many events, and why, and the command line reports it.
class _Failing:
    def __init__(self, error: Exception, *, after: int = 0) -> None:
        self.error, self.after, self.seen = error, after, 0

    def handle(self, event: Event) -> None:
        self.seen += 1
        if self.seen > self.after:
            raise self.error


def _event(sequence: int) -> Event:
    return Event(type=EventType.MODEL_INVOKED, execution_id="e1", sequence=sequence)


def test_the_bus_says_which_sink_lost_how_many_events_and_why():
    kept = MemorySink()
    full = _Failing(OSError(28, "No space left on device"), after=2)
    broken = _Failing(RuntimeError("secret detail that is not repeated"))
    bus = EventBus([kept])
    bus.add(full, name="events_file")
    bus.add(broken)
    assert bus.undelivered() == ()
    for sequence in range(5):
        bus.publish(_event(sequence))
    # A failing sink costs the others nothing, and is tried again each time.
    assert len(kept.events) == 5 and full.seen == 5 and broken.seen == 5
    assert bus.sink_errors == 8
    # In the order they first failed.
    first, second = bus.undelivered()
    # A sink that was given no name is called by its class. An error that
    # is not the operating system's is named by its class only: its text
    # could hold anything an event holds.
    assert (first.sink, first.events, first.error) == ("_Failing", 5, "RuntimeError")
    assert (second.sink, second.events, second.error) == (
        "events_file",
        3,
        "OSError: No space left on device",
    )


def test_the_first_reason_is_the_one_that_is_kept():
    class Changing:
        def __init__(self) -> None:
            self.errors = [IsADirectoryError(21, "Is a directory"), ValueError("later")]

        def handle(self, event: Event) -> None:
            raise self.errors.pop(0)

    bus = EventBus()
    bus.add(Changing(), name="events_file")
    bus.publish(_event(0))
    bus.publish(_event(1))
    (lost,) = bus.undelivered()
    assert (lost.events, lost.error) == (2, "IsADirectoryError: Is a directory")


def test_an_events_file_is_checked_and_nothing_is_left_behind(tmp_path):
    # Not there yet, in a directory that is not there yet: nothing is in the
    # way, and asking made neither.
    fresh = tmp_path / "logs" / "deep" / "events.jsonl"
    assert event_file_problem(fresh) is None
    assert not (tmp_path / "logs").exists()
    # There already: opened for appending, and what it holds is not touched.
    kept = tmp_path / "kept.jsonl"
    kept.write_text("{}\n", encoding="utf-8")
    assert event_file_problem(kept) is None and kept.read_text(encoding="utf-8") == "{}\n"

    # A directory where the file should be.
    directory = tmp_path / "events"
    directory.mkdir()
    problem = event_file_problem(directory)
    assert problem is not None and problem.split(":")[0] in {
        "IsADirectoryError",
        "PermissionError",  # what Windows calls opening a directory
    }
    # A file where a directory should be, however deep below it.
    blocker = tmp_path / "a-file"
    blocker.write_text("x", encoding="utf-8")
    for below in (blocker / "events.jsonl", blocker / "deep" / "er" / "events.jsonl"):
        assert (event_file_problem(below) or "").startswith("NotADirectoryError")
    assert blocker.read_text(encoding="utf-8") == "x"
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["a-file", "events", "kept.jsonl"]


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs a directory this account may not write: not as root, and not by mode on Windows",
)
def test_a_directory_this_account_may_not_write_is_refused(tmp_path):
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    try:
        assert (event_file_problem(locked / "events.jsonl") or "").startswith("PermissionError")
        assert (event_file_problem(locked / "a" / "b.jsonl") or "").startswith("PermissionError")
    finally:
        locked.chmod(0o700)


def test_a_sink_for_a_file_that_cannot_be_made_is_built_and_loses_its_events(tmp_path):
    """Before B08 building it raised, and `vanthor run` ended in a traceback.
    Now the failure is the bus's to count, like any other."""
    blocker = tmp_path / "a-file"
    blocker.write_text("x", encoding="utf-8")
    bus = EventBus()
    bus.add(JsonlSink(blocker / "events.jsonl"), name="events_file")
    bus.publish(_event(0))
    (lost,) = bus.undelivered()
    assert lost.events == 1 and lost.sink == "events_file"
