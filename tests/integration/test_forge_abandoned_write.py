"""A file write whose caller stopped waiting for it (Phase 1, B11).

``repo_write`` blocks (a file, the store's write lock), so its work runs in
a thread, and Python can't end a thread. When the tool's timeout passes, or
the run is stopped, the caller goes on and the thread is still there. What
these tests pin:

* a write that had **not begun** when its caller gave up writes nothing,
  and leaves no intent and no row;
* a write that **had begun** is finished and recorded, so the ledger and
  the checkout agree, and the caller was told to look;
* a stop after the first file keeps the second from being written.

Everything is a disposable checkout and database below ``tmp_path``.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import sqlite3
import threading
from pathlib import Path

import pytest

from tests.conftest import Harness
from tests.forge_helpers import (
    FORGE_SCOPE,
    Calls,
    approved_assignment,
    lease_of,
    make_checkout,
)
from vanthor.core.messages import ToolCall
from vanthor.forge import files
from vanthor.forge.tools import file_tools
from vanthor.gateway.mock import ScriptedMockProvider, final, tool_use
from vanthor.memory.forge import ABSENT
from vanthor.runtime.state import ExecutionState as S
from vanthor.security.policy import AllowlistPolicy, ApprovalRequest, ApprovalResponse
from vanthor.tools.registry import ToolRegistry

SECOND = {"path": "src/second.py", "content": "second = 2", "expected_sha256": ABSENT}


@pytest.fixture
def forge(tmp_path: Path):
    """An approved assignment in the stage that writes, with one file
    written already."""
    root = make_checkout((tmp_path / "repo").resolve())
    db = tmp_path / "data" / "vanthor.db"
    store, assignment = approved_assignment(db, root)
    calls = Calls(store, assignment)
    first = calls("repo_write", path="src/first.py", content="first = 1", expected_sha256=ABSENT)
    assert first["written"]
    return root, db, store, assignment, calls


class Approved:
    """The approval a person stored with the coder beforehand: the worker
    asks nobody (ADR-0022)."""

    async def request(self, request: ApprovalRequest) -> ApprovalResponse:
        return ApprovalResponse(approved=True, method="preapproved")


class Held:
    """The database's write lock, held as another writer would hold it (a
    worker that is ending a task, a person at another terminal)."""

    def __init__(self, db: Path) -> None:
        self._connection = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
        self._connection.execute("BEGIN IMMEDIATE")

    def release(self) -> None:
        self._connection.execute("ROLLBACK")
        self._connection.close()


def raw(db: Path, sql: str) -> list[tuple]:
    connection = sqlite3.connect(db)
    try:
        return connection.execute(sql).fetchall()
    finally:
        connection.close()


def ledger(db: Path) -> list[str]:
    return [str(row[0]) for row in raw(db, "SELECT path FROM forge_changes ORDER BY path")]


def open_intents(db: Path) -> int:
    return raw(db, "SELECT COUNT(*) FROM forge_write_intents WHERE batch_id != '' OR writes != ''")[
        0
    ][0]


def refusals(db: Path) -> list[tuple[str, str]]:
    rows = raw(db, "SELECT data FROM audit_log WHERE type = 'forge.refused' ORDER BY sequence")
    return [(json.loads(row[0])["what"], json.loads(row[0])["reason"]) for row in rows]


def reaches_the_store(store, monkeypatch) -> threading.Event:
    """Set when a write's thread has got as far as the store, which is
    where it then waits for the lock ``Held`` holds. The tests below read
    this. They do not guess how long a thread takes to start (B12)."""
    reached = threading.Event()
    record_write = store.record_write

    def recording(*args, **kwargs):
        reached.set()
        return record_write(*args, **kwargs)

    monkeypatch.setattr(store, "record_write", recording)
    return reached


def prepared(calls: Calls, arguments: dict[str, object]):
    outcome = calls.registry.validate("repo_write", arguments, frozenset(calls.registry.names()))
    assert outcome.ok and outcome.tool is not None and outcome.arguments is not None
    return outcome.tool, outcome.arguments


# ------------------------------------------------ the caller gave up first
def test_the_tool_that_writes_is_cancelled_with_its_caller_and_the_readers_change_nothing(forge):
    """What the rest rests on: ``repo_write`` is a coroutine, so a timeout
    or a stop reaches it as a cancellation, which is passed on to the
    thread its work runs in. The three tools that read stay plain
    functions: left running, they change nothing."""
    calls = forge[4]
    kinds = {
        name: inspect.iscoroutinefunction(calls.registry.get(name).handler)
        for name in calls.registry.names()
    }
    assert kinds == {
        "repo_list": False,
        "repo_read": False,
        "repo_search": False,
        "repo_write": True,
    }


def test_a_write_whose_caller_timed_out_before_it_began_writes_nothing(forge, monkeypatch):
    root, db, store, _assignment, calls = forge
    held = Held(db)
    reached = reaches_the_store(store, monkeypatch)
    tool, arguments = prepared(calls, SECOND)

    async def timed_out() -> dict:
        result = await calls.registry.execute(tool, arguments, calls.context, timeout_seconds=0.3)
        # The timeout is what is tested, so it is a fixed time. What it
        # assumes is said out loud: the thread was waiting at the store.
        assert reached.is_set(), "the write had not reached the store within the tool's timeout"
        # The caller has its answer. Only now does the other writer finish,
        # and the thread that was waiting for it goes on.
        held.release()
        return json.loads(result.content)

    answer = asyncio.run(timed_out())  # returns when the handler's thread has ended
    assert answer["error"]["code"] == "tool_timeout"
    assert not (root / "src/second.py").exists()
    assert ledger(db) == ["src/first.py"] and open_intents(db) == 0
    assert refusals(db)[-1] == ("repo_write", "abandoned")
    # Nothing is left in the way: the same write, asked again, is made.
    again = calls("repo_write", **SECOND)
    assert again["written"] and (root / "src/second.py").read_bytes() == b"second = 2"
    assert ledger(db) == ["src/first.py", "src/second.py"]


def test_a_write_whose_run_was_stopped_before_it_began_writes_nothing(forge, monkeypatch):
    """A stop cancels the wait for the tool (the runtime's ``_until_stopped``).
    The thread is not cancelled by that, and must not write after it."""
    root, db, store, _assignment, calls = forge
    held = Held(db)
    reached = reaches_the_store(store, monkeypatch)
    tool, arguments = prepared(calls, SECOND)

    async def stopped() -> None:
        waiting = asyncio.ensure_future(calls.registry.execute(tool, arguments, calls.context))
        assert await asyncio.to_thread(reached.wait, 10)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        held.release()

    asyncio.run(stopped())
    assert not (root / "src/second.py").exists()
    assert ledger(db) == ["src/first.py"] and open_intents(db) == 0
    assert refusals(db)[-1] == ("repo_write", "abandoned")


# ------------------------------------------------ where the write is made
def test_the_tools_module_is_handed_its_thread_and_without_one_writes_on_the_loop(
    forge, monkeypatch
):
    """``forge/tools.py`` starts nothing itself, a thread included: a
    security test pins what it imports. How to leave the event loop is
    handed to it by whoever builds the tools (the worker does, and so does
    the helper these tests use). Tools built without it make a write on
    the loop, where no timeout and no stop can overtake it."""
    _root, _db, store, assignment, calls = forge
    where: list[int] = []
    write_file = files.write_file

    def seen(*args, **kwargs):
        where.append(threading.get_ident())
        return write_file(*args, **kwargs)

    monkeypatch.setattr(files, "write_file", seen)
    on_loop = ToolRegistry(
        file_tools(
            store,
            assignment,
            data_directory=store.path.parent,
            task_id=calls.task_id,
            lease_token=lease_of(store.path, calls.task_id),
            write=True,
        )
    )
    assert inspect.iscoroutinefunction(on_loop.get("repo_write").handler)

    async def both() -> tuple[int, dict, dict]:
        tool, arguments = prepared(calls, SECOND)
        threaded = await calls.registry.execute(tool, arguments, calls.context)
        third = {"path": "src/third.py", "content": "third = 3", "expected_sha256": ABSENT}
        outcome = on_loop.validate("repo_write", third, frozenset(on_loop.names()))
        assert outcome.ok and outcome.tool is not None and outcome.arguments is not None
        inline = await on_loop.execute(outcome.tool, outcome.arguments, calls.context)
        return threading.get_ident(), json.loads(threaded.content), json.loads(inline.content)

    loop_thread, threaded, inline = asyncio.run(both())
    assert threaded["written"] and inline["written"]
    assert where[0] != loop_thread and where[1] == loop_thread


# ------------------------------------------------ the write had begun
def test_a_write_that_had_begun_is_finished_recorded_and_the_caller_is_told(forge, monkeypatch):
    root, db, _store, _assignment, calls = forge
    begun, go_on = threading.Event(), threading.Event()
    write_file = files.write_file

    def slow(*args, **kwargs):
        begun.set()
        assert go_on.wait(10)
        return write_file(*args, **kwargs)

    monkeypatch.setattr(files, "write_file", slow)
    tool, arguments = prepared(calls, SECOND)

    async def timed_out() -> dict:
        waiting = asyncio.ensure_future(
            calls.registry.execute(tool, arguments, calls.context, timeout_seconds=0.3)
        )
        assert await asyncio.to_thread(begun.wait, 10)
        result = await waiting
        go_on.set()
        return json.loads(result.content)

    answer = asyncio.run(timed_out())
    assert answer["error"]["code"] == "tool_timeout"
    # The caller is not told "nothing happened": it is told to look.
    assert "may still" in answer["error"]["message"]
    # What was in flight is accounted for: the file, its row, and no intent.
    assert (root / "src/second.py").read_bytes() == b"second = 2"
    assert ledger(db) == ["src/first.py", "src/second.py"] and open_intents(db) == 0
    assert ("repo_write", "abandoned") not in refusals(db)


# ------------------------------------------------ a stop between two files
def test_a_stop_after_the_first_file_keeps_the_second_from_being_written(forge):
    root, db, _store, _assignment, calls = forge
    asked: list[int] = []

    def stop_after_the_first_tool() -> str | None:
        # The checks of a run, in order: before the run, before the model
        # call, then before each tool call starts and before it executes.
        # The fifth is asked when the first tool has run.
        asked.append(1)
        return "stop requested" if len(asked) > 4 else None

    def write(number: int, path: str) -> ToolCall:
        return ToolCall(
            id=f"call_{number}",
            name="repo_write",
            arguments={"path": path, "content": f"n = {number}", "expected_sha256": ABSENT},
        )

    provider = ScriptedMockProvider(
        [tool_use(write(1, "src/third.py"), write(2, "src/fourth.py")), final("done")]
    )
    harness = Harness(
        provider,
        registry=calls.registry,
        policy=AllowlistPolicy(["repo_write"]),
        approver=Approved(),
        stop_check=stop_after_the_first_tool,
    )
    execution = harness.run(
        "write two files", user_id=FORGE_SCOPE.user_id, workspace_id=FORGE_SCOPE.workspace_id
    )
    assert (execution.state, execution.error_code) == (S.CANCELLED, "stopped")
    assert (root / "src/third.py").read_bytes() == b"n = 1"
    assert not (root / "src/fourth.py").exists()
    assert ledger(db) == ["src/first.py", "src/third.py"] and open_intents(db) == 0
    assert len(provider.requests) == 1
