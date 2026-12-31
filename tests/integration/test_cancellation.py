"""Stopping a run: Ctrl-C, the stop check and the stop file (ADR-0018, slice 2)."""

from __future__ import annotations

import asyncio
import io
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from pydantic import BaseModel

from tests.conftest import Harness
from vanthor.cli import interrupt as interrupt_module
from vanthor.cli import main as main_module
from vanthor.cli.interrupt import EXIT_INTERRUPTED, InterruptHandler, handling_interrupts
from vanthor.cli.main import EXIT_EXECUTION_FAILED, EXIT_OK, main
from vanthor.cli.stop import stop_check, stop_reason
from vanthor.core.messages import ToolCall
from vanthor.gateway.mock import ScriptedMockProvider, final, tool_use
from vanthor.gateway.provider import ModelRequest, ModelResponse
from vanthor.memory import Scope, SQLiteSecurityStore, SQLiteSessionStore
from vanthor.observability.events import EventType as E
from vanthor.observability.events import render
from vanthor.runtime.execution import CancellationToken
from vanthor.runtime.state import ExecutionState as S
from vanthor.security.policy import AllowlistPolicy, ApprovalRequest
from vanthor.tools.base import Tool
from vanthor.tools.registry import ToolRegistry

REPO = Path(__file__).resolve().parents[2]
#: Longer than the second the stop-file test used to wait for a start.
SLOW_START_SECONDS = 2.5
_SLOW_START = "import os, time\ntime.sleep(float(os.environ['SLOW_START_SECONDS']))\n"
SCOPE = Scope(user_id="local", workspace_id="personal")
POSIX_SIGNALS = pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows can't deliver Ctrl-C to one child process: os.kill(pid, SIGINT) ends it "
    "outright, and CTRL_C_EVENT goes to every process on the console, the test runner "
    "included. What the handler does is tested directly, on every platform, below.",
)


def call(number: int = 1) -> ToolCall:
    return ToolCall(
        id=f"c{number}", name="calculator", arguments={"operation": "add", "a": number, "b": 1}
    )


class Slow:
    """A model call that takes 30 seconds unless something abandons it."""

    name = "mock"

    def __init__(self) -> None:
        self.started = threading.Event()

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.started.set()
        await asyncio.sleep(30)
        raise AssertionError("unreachable")


async def under_way(provider: Slow) -> None:
    """Until the model call has begun. The provider says so: nothing here
    guesses how long a run takes to get there (Phase 1, B12)."""
    assert await asyncio.to_thread(provider.started.wait, 10)


def audit_types(db: Path) -> list[tuple[str, dict]]:
    return [(r.type, r.data) for r in SQLiteSecurityStore(db).list_records(SCOPE)]


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "data" / "vanthor.db"


# ================================================================ the token
def test_cancel_is_first_come_and_keeps_its_reason_and_source():
    token = CancellationToken()
    assert not token.cancelled and token.source is None
    token.cancel("stop file", source="stop_file")
    token.interrupt("ctrl-c")
    assert (token.cancelled, token.reason, token.source) == (True, "stop file", "stop_file")


def test_interrupt_tells_its_listeners_and_cancel_does_not():
    token, heard = CancellationToken(), []
    unsubscribe = token.subscribe(lambda: heard.append(1))
    token.cancel()
    assert heard == []
    token.interrupt()
    assert heard == [1]
    unsubscribe()
    unsubscribe()  # twice is harmless
    token.interrupt()
    assert heard == [1]


# ================================================================ interrupting a run
def test_an_interrupt_abandons_the_model_call_and_the_run_returns_cancelled(db):
    provider, token = Slow(), CancellationToken()
    sessions = SQLiteSessionStore(db)
    h = Harness(provider, sessions=sessions, audit=SQLiteSecurityStore(db))

    def press() -> None:
        assert provider.started.wait(timeout=10)
        token.interrupt("interrupted by the user (Ctrl-C)")

    presser = threading.Thread(target=press)
    presser.start()
    started = time.monotonic()
    # It returns. It does not raise, and it does not wait for the model.
    execution = h.run(cancel=token, session_id="ses_1")
    presser.join(timeout=10)
    assert time.monotonic() - started < 10

    assert (execution.state, execution.error_code) == (S.CANCELLED, "cancelled")
    assert execution.error_message == "interrupted by the user (Ctrl-C)"
    assert execution.cancel_source == "interrupt"
    # Its events end the way every run's do.
    last = [e for e in h.sink.events if e.type is E.EXECUTION_FAILED]
    assert len(last) == 1 and last[0].data["state"] == "cancelled"
    assert E.USAGE_REPORTED in h.sink.types()
    # The call that was in flight may have cost something: unknown, not zero.
    assert execution.cost.total is None or execution.cost.by_model == ()
    # Nothing of the unfinished turn was stored.
    assert not execution.session_saved and sessions.get_session(SCOPE, "ses_1") is None
    # And the log has it, with a word of the harness's own for the cause.
    assert audit_types(db) == [("run.cancelled", {"source": "interrupt"})]


def test_an_interrupt_during_a_tool_abandons_the_wait_for_it():
    token, entered = CancellationToken(), threading.Event()

    class NoArgs(BaseModel):
        pass

    async def hang(arguments: NoArgs, context: object) -> str:
        entered.set()
        await asyncio.sleep(30)
        return "never"

    tool = Tool(
        name="hang", description="waits", args_model=NoArgs, handler=hang, timeout_seconds=60
    )
    provider = ScriptedMockProvider([tool_use(ToolCall(id="c1", name="hang")), final("never")])
    h = Harness(provider, registry=ToolRegistry([tool]), policy=AllowlistPolicy(["hang"]))
    threading.Thread(
        target=lambda: (entered.wait(timeout=10), token.interrupt("stop")), daemon=True
    ).start()
    execution = h.run(cancel=token)
    assert execution.state is S.CANCELLED and len(provider.requests) == 1
    assert E.TOOL_COMPLETED not in h.sink.types()


def test_an_interrupt_during_an_approval_question_ends_the_run():
    token, asked = CancellationToken(), threading.Event()
    ran: list[int] = []

    class NoArgs(BaseModel):
        pass

    class Waiting:
        async def request(self, request: ApprovalRequest) -> bool:
            asked.set()
            await asyncio.sleep(30)
            return True

    tool = Tool(
        name="probe",
        description="d",
        args_model=NoArgs,
        handler=lambda a, c: ran.append(1),
        requires_approval=True,
    )
    provider = ScriptedMockProvider([tool_use(ToolCall(id="c1", name="probe")), final("x")])
    h = Harness(
        provider,
        registry=ToolRegistry([tool]),
        policy=AllowlistPolicy(["probe"]),
        approver=Waiting(),
    )
    threading.Thread(
        target=lambda: (asked.wait(timeout=10), token.interrupt("stop")), daemon=True
    ).start()
    assert h.run(cancel=token).state is S.CANCELLED and ran == []


def test_a_task_cancelled_from_outside_still_raises_even_if_also_interrupted():
    provider, token = Slow(), CancellationToken()
    h = Harness(provider)

    async def scenario() -> None:
        task = asyncio.create_task(h.runtime.run("x", cancel=token))
        await under_way(provider)
        token.interrupt("ctrl-c")
        task.cancel()  # the caller's own cancellation must not be swallowed
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert h.sink.events[-1].data["state"] == "cancelled"


def test_an_interrupt_after_the_run_has_ended_does_not_cancel_the_caller():
    token = CancellationToken()
    h = Harness(ScriptedMockProvider([final("done")]))

    async def scenario() -> str:
        execution = await h.runtime.run("x", cancel=token)
        token.interrupt("too late")
        await asyncio.sleep(0.05)  # would raise CancelledError if the caller had been hit
        return execution.state.value

    assert asyncio.run(scenario()) == "completed"


def test_a_token_interrupted_before_the_run_starts_ends_it_at_once():
    token = CancellationToken()
    token.interrupt("already")
    provider = ScriptedMockProvider([final("never")])
    execution = Harness(provider).run(cancel=token)
    assert execution.state is S.CANCELLED and provider.requests == []
    assert execution.cancel_source == "interrupt"


def test_a_cooperative_cancel_between_two_tool_calls_stops_before_the_second():
    token = CancellationToken()
    ran: list[str] = []

    class NoArgs(BaseModel):
        pass

    def first(arguments: NoArgs, context: object) -> str:
        ran.append("first")
        token.cancel("enough")
        return "ok"

    tools = ToolRegistry(
        [
            Tool(name="first", description="d", args_model=NoArgs, handler=first),
            Tool(
                name="second",
                description="d",
                args_model=NoArgs,
                handler=lambda a, c: ran.append("second"),
            ),
        ]
    )
    provider = ScriptedMockProvider(
        [tool_use(ToolCall(id="c1", name="first"), ToolCall(id="c2", name="second")), final("x")]
    )
    h = Harness(provider, registry=tools, policy=AllowlistPolicy(["first", "second"]))
    execution = h.run(cancel=token)
    assert (execution.state, execution.error_message) == (S.CANCELLED, "enough")
    assert ran == ["first"] and execution.cancel_source == "caller"


# ================================================================ the stop check
def test_a_stop_before_the_run_makes_no_model_call(db):
    provider = ScriptedMockProvider([final("never")])
    h = Harness(provider, stop_check=lambda: "stop requested", audit=SQLiteSecurityStore(db))
    execution = h.run()
    assert (execution.state, execution.error_code) == (S.CANCELLED, "stopped")
    assert execution.error_message == "stop requested" and provider.requests == []
    assert execution.cancel_source == "stop_file"
    assert "[LIMIT] stop reached (stop requested)" in [render(e) for e in h.sink.events]
    assert audit_types(db) == [("run.cancelled", {"source": "stop_file"})]


def test_a_stop_is_seen_between_iterations_and_before_each_tool_call():
    asked: list[int] = []

    def after(count: int):
        def check() -> str | None:
            asked.append(1)
            return "stop requested" if len(asked) > count else None

        return check

    def run_with(count: int) -> tuple[Harness, ScriptedMockProvider]:
        asked.clear()
        provider = ScriptedMockProvider([tool_use(call(1), call(2)), tool_use(call(3)), final("x")])
        h = Harness(provider, stop_check=after(count))
        assert h.run().state is (S.CANCELLED if count < 9 else S.COMPLETED)
        return h, provider

    # The checks of a run that is never stopped, in order: before the run,
    # before model call 1, then for each tool call before it starts and
    # before it executes, before model call 2, and so on.
    h, provider = run_with(99)
    assert len(asked) == 1 + 1 + 4 + 1 + 2 + 1 and len(provider.requests) == 3
    # Stopped at the third question: after the first model call, before any tool.
    h, provider = run_with(2)
    assert len(provider.requests) == 1 and E.TOOL_COMPLETED not in h.sink.types()
    # Stopped at the fifth: the first tool ran, the second did not.
    h, provider = run_with(4)
    assert h.sink.types().count(E.TOOL_COMPLETED) == 1 and len(provider.requests) == 1
    # Stopped at the seventh: both tools ran, the second model call was not made.
    h, provider = run_with(6)
    assert h.sink.types().count(E.TOOL_COMPLETED) == 2 and len(provider.requests) == 1


def test_a_stop_that_arrives_while_a_person_is_asked_keeps_the_tool_from_running():
    stopped: list[str] = []
    ran: list[int] = []

    class NoArgs(BaseModel):
        pass

    class SaysYesTooLate:
        async def request(self, request: ApprovalRequest) -> bool:
            stopped.append("now")
            return True

    tool = Tool(
        name="probe",
        description="d",
        args_model=NoArgs,
        handler=lambda a, c: ran.append(1),
        requires_approval=True,
    )
    provider = ScriptedMockProvider([tool_use(ToolCall(id="c1", name="probe")), final("x")])
    h = Harness(
        provider,
        registry=ToolRegistry([tool]),
        policy=AllowlistPolicy(["probe"]),
        approver=SaysYesTooLate(),
        stop_check=lambda: "stop requested" if stopped else None,
    )
    assert h.run().state is S.CANCELLED and ran == []


def test_a_stop_check_that_fails_is_a_stop():
    def broken() -> str | None:
        raise PermissionError("no")

    provider = ScriptedMockProvider([final("never")])
    execution = Harness(provider, stop_check=broken).run()
    assert (execution.state, execution.error_code) == (S.CANCELLED, "stopped")
    assert execution.error_message == "the stop check failed (PermissionError)"
    assert provider.requests == []


def test_a_stopped_run_saves_no_session(db):
    sessions = SQLiteSessionStore(db)
    count: list[int] = []

    def check() -> str | None:
        count.append(1)
        return "stop requested" if len(count) > 2 else None

    provider = ScriptedMockProvider([tool_use(call()), final("x")])
    execution = Harness(provider, sessions=sessions, stop_check=check).run(session_id="ses_1")
    assert execution.state is S.CANCELLED and not execution.session_saved
    assert sessions.get_session(SCOPE, "ses_1") is None


# ================================================================ the stop file
def test_stop_reason_knows_a_file_a_directory_a_dangling_link_and_nothing(tmp_path):
    path = tmp_path / "STOP"
    assert stop_reason(path) is None and stop_check(path)() is None
    # A parent that is a file: there can be no stop file there.
    (tmp_path / "plain").write_text("x", encoding="utf-8")
    assert stop_reason(tmp_path / "plain" / "STOP") is None
    path.write_text("", encoding="utf-8")
    assert "exists" in (stop_reason(path) or "")
    path.unlink()
    path.mkdir()
    assert "exists" in (stop_check(path)() or "")
    path.rmdir()
    try:
        path.symlink_to(tmp_path / "nowhere")
    except (OSError, NotImplementedError):  # no privilege for links on this Windows
        return
    assert "exists" in (stop_reason(path) or "")


def test_a_stop_file_that_cannot_be_looked_at_counts_as_a_stop(tmp_path, monkeypatch):
    def refuse(path: object) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(os, "lstat", refuse)
    reason = stop_reason(tmp_path / "STOP")
    assert reason is not None and "can't be checked (Permission denied)" in reason


def cli(*argv: str, stdin: io.StringIO | None = None) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), stdout=out, stderr=err, stdin=stdin or io.StringIO())
    return code, out.getvalue(), err.getvalue()


@pytest.fixture
def env(monkeypatch, db: Path) -> Path:
    for key in list(os.environ):
        if key.startswith("VANTHOR_") or key == "ANTHROPIC_API_KEY":
            monkeypatch.delenv(key)
    monkeypatch.setenv("VANTHOR_DB_PATH", str(db))
    return db


def test_vanthor_stop_creates_reports_and_clears_the_file(env, monkeypatch):
    stop_file = env.parent / "STOP"
    code, out, _ = cli("stop", "--status")
    assert code == EXIT_OK and out.startswith("Not stopped") and not env.parent.exists()

    code, out, _ = cli("stop")
    assert code == EXIT_OK and f"Stopped. Created {stop_file}" in out
    assert stop_file.read_text(encoding="utf-8").startswith("stopped by os:")
    assert not env.exists()  # stopping needs no database and makes none
    code, out, _ = cli("stop")
    assert code == EXIT_OK and "already stopped" in out
    code, out, _ = cli("stop", "--status")
    assert code == EXIT_EXECUTION_FAILED and out.startswith("Stopped: the stop file")

    # No run starts, in any workspace that shares the directory.
    for workspace in ("personal", "other"):
        monkeypatch.setenv("VANTHOR_WORKSPACE_ID", workspace)
        code, out, err = cli("run", "Calculate 25 multiplied by 17")
        assert code == EXIT_EXECUTION_FAILED and out == ""
        assert "error: not started: the stop file" in err and "vanthor stop --clear" in err
    monkeypatch.delenv("VANTHOR_WORKSPACE_ID")

    code, out, _ = cli("stop", "--clear")
    assert code == EXIT_OK and "Runs can start again" in out and not stop_file.exists()
    code, out, _ = cli("stop", "--clear")
    assert code == EXIT_OK and "were not stopped" in out
    code, out, _ = cli("run", "Calculate 25 multiplied by 17", "--quiet")
    assert code == EXIT_OK and "425" in out


def test_stop_file_setting_moves_it_and_clear_leaves_what_it_did_not_make(
    env, tmp_path, monkeypatch
):
    elsewhere = tmp_path / "elsewhere" / "halt"
    monkeypatch.setenv("VANTHOR_STOP_FILE", str(elsewhere))
    assert cli("stop")[0] == EXIT_OK and elsewhere.is_file()
    assert not (env.parent / "STOP").exists()
    assert cli("run", "x")[0] == EXIT_EXECUTION_FAILED
    elsewhere.unlink()
    elsewhere.mkdir()
    code, _out, err = cli("stop", "--clear")
    assert code == EXIT_EXECUTION_FAILED and "is not a file" in err and elsewhere.is_dir()
    assert cli("run", "x")[0] == EXIT_EXECUTION_FAILED


def test_a_stop_file_created_during_a_run_ends_it_as_cancelled(env, tmp_path, monkeypatch):
    events_file = tmp_path / "events.jsonl"
    stop_file = env.parent / "STOP"
    monkeypatch.setenv("VANTHOR_AUDIT", "true")

    class StopsHalfWay(ScriptedMockProvider):
        async def complete(self, request: ModelRequest) -> ModelResponse:
            response = await super().complete(request)
            if len(self.requests) == 1:
                # What another terminal's `vanthor stop` does.
                stop_file.write_text("", encoding="utf-8")
            return response

    monkeypatch.setattr(
        main_module, "build_scenario", lambda name: StopsHalfWay([tool_use(call()), final("never")])
    )
    code, out, err = cli(
        "run", "x", "--scenario", "slow", "--save", "--events-file", str(events_file), "--json"
    )
    summary = json.loads(out)
    assert code == EXIT_EXECUTION_FAILED  # 130 is for Ctrl-C
    assert (summary["state"], summary["error_code"]) == ("cancelled", "stopped")
    assert summary["cancelled_by"] == "stop_file" and summary["session_saved"] is False
    assert summary["tool_calls"] == 0 and "Traceback" not in err
    listed = json.loads(cli("audit", "list", "--json")[1])["records"]
    assert [(r["type"], r["data"]) for r in listed] == [("run.cancelled", {"source": "stop_file"})]
    assert json.loads(cli("sessions", "list", "--json")[1])["sessions"] == []


# ================================================================ the handler
def test_the_first_signal_interrupts_the_run_and_the_second_forces_an_exit():
    token, err, forced = CancellationToken(), io.StringIO(), []
    handler = InterruptHandler(token, err, force=lambda: forced.append(1))
    handler(signal.SIGINT, None)
    assert token.cancelled and token.source == "interrupt"
    assert token.reason == "interrupted by the user (Ctrl-C)" and forced == []
    assert "ending the run. Press Ctrl-C again to exit immediately" in err.getvalue()
    handler(signal.SIGINT, None)
    assert forced == [1] and "exiting now" in err.getvalue()
    handler()
    assert forced == [1, 1] and handler.count == 3


def test_the_handler_wakes_a_run_that_is_waiting():
    provider, token = Slow(), CancellationToken()
    handler = InterruptHandler(token, io.StringIO(), announce=False)
    h = Harness(provider)

    async def scenario():
        task = asyncio.create_task(h.runtime.run("x", cancel=token))
        await under_way(provider)
        handler(signal.SIGINT, None)  # in the loop's thread, like a real signal
        return await asyncio.wait_for(task, timeout=10)

    assert asyncio.run(scenario()).state is S.CANCELLED


def test_the_handler_survives_a_stream_that_refuses_to_be_written_to():
    class Refusing(io.StringIO):
        def write(self, text: str) -> int:
            raise RuntimeError("reentrant call inside <_io.BufferedWriter>")

    token = CancellationToken()
    InterruptHandler(token, Refusing())(signal.SIGINT, None)
    assert token.cancelled


def test_handlers_are_installed_for_the_block_and_put_back_after():
    before = signal.getsignal(signal.SIGINT)
    handler = InterruptHandler(CancellationToken(), io.StringIO(), force=lambda: None)
    with handling_interrupts(handler) as installed:
        assert installed is True and signal.getsignal(signal.SIGINT) is handler
        if hasattr(signal, "SIGTERM"):
            assert signal.getsignal(signal.SIGTERM) is handler
    assert signal.getsignal(signal.SIGINT) is before
    with pytest.raises(RuntimeError), handling_interrupts(handler):
        raise RuntimeError("inside")
    assert signal.getsignal(signal.SIGINT) is before


def test_outside_the_main_thread_no_handler_is_installed():
    before = signal.getsignal(signal.SIGINT)
    seen: list[bool] = []

    def elsewhere() -> None:
        with handling_interrupts(InterruptHandler(CancellationToken(), io.StringIO())) as installed:
            seen.append(installed)

    thread = threading.Thread(target=elsewhere)
    thread.start()
    thread.join(timeout=10)
    assert seen == [False] and signal.getsignal(signal.SIGINT) is before


def test_the_cli_run_survives_being_called_from_a_worker_thread(env):
    result: list[tuple[int, str, str]] = []
    thread = threading.Thread(
        target=lambda: result.append(cli("run", "Calculate 2 plus 2", "--quiet"))
    )
    thread.start()
    thread.join(timeout=60)
    assert result and result[0][0] == EXIT_OK


def test_a_raised_signal_in_this_process_ends_the_cli_run_as_cancelled(env, monkeypatch):
    """The whole path with a real signal, in-process: ``signal.raise_signal``
    works on every platform, Windows included."""
    token_seen: list[str] = []

    class RaisesCtrlC(ScriptedMockProvider):
        async def complete(self, request: ModelRequest) -> ModelResponse:
            signal.raise_signal(signal.SIGINT)
            token_seen.append("raised")
            await asyncio.sleep(30)  # abandoned by the interrupt
            raise AssertionError("unreachable")

    monkeypatch.setattr(main_module, "build_scenario", lambda name: RaisesCtrlC([final("never")]))
    before = signal.getsignal(signal.SIGINT)
    code, out, err = cli("run", "x", "--scenario", "slow")
    assert code == EXIT_INTERRUPTED == 130 and token_seen == ["raised"]
    assert "VANTHOR: execution cancelled (cancelled: interrupted by the user (Ctrl-C))" in out
    assert "[VANTHOR] Interrupted: ending the run" in err and "Traceback" not in err
    assert "[CORE] Execution ended: cancelled" in err
    assert signal.getsignal(signal.SIGINT) is before


def test_ctrl_c_outside_a_run_is_an_exit_code_and_not_a_traceback(env, monkeypatch):
    def interrupted(*args: object, **kwargs: object) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr(main_module, "_cmd_tools", interrupted)
    code, out, err = cli("tools")
    assert (code, out, err) == (EXIT_INTERRUPTED, "", "\ninterrupted\n")


def test_force_exit_is_what_the_handler_uses_by_default():
    handler = InterruptHandler(CancellationToken(), io.StringIO())
    assert handler._force is interrupt_module._force_exit


# ================================================================ real signals, real processes
def start(
    tmp_path: Path, *argv: str, script: bool = False, **extra_env: str
) -> subprocess.Popen[str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("VANTHOR_") and key != "ANTHROPIC_API_KEY"
    }
    env |= {
        "VANTHOR_DB_PATH": str(tmp_path / "state" / "vanthor.db"),
        "PYTHONPATH": str(REPO / "src"),
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUNBUFFERED": "1",
    } | extra_env
    command = [sys.executable, *argv] if script else [sys.executable, "-m", "vanthor", *argv]
    return subprocess.Popen(  # noqa: S603 - a fixed interpreter and test-chosen arguments
        command,
        env=env,
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )


def wait_for_line(process: subprocess.Popen[str], needle: str) -> str:
    """Read the child's stderr until a line contains ``needle``."""
    seen = []
    assert process.stderr is not None
    for line in process.stderr:
        seen.append(line)
        if needle in line:
            return "".join(seen)
    raise AssertionError(f"the process ended before printing {needle!r}:\n{''.join(seen)}")


def end(process: subprocess.Popen[str]) -> None:
    """Make sure the child is gone and its pipes are closed, whatever happened."""
    process.kill()
    process.wait(timeout=30)
    for stream in (process.stdout, process.stderr):
        if stream is not None and not stream.closed:
            stream.close()


def run_cli(tmp_path: Path, *argv: str) -> subprocess.CompletedProcess[str]:
    process = start(tmp_path, *argv)
    out, err = process.communicate(timeout=120)
    return subprocess.CompletedProcess(process.args, process.returncode, out, err)


@POSIX_SIGNALS
@pytest.mark.parametrize("signal_name", ["SIGINT", "SIGTERM"])
def test_ctrl_c_ends_a_real_run_cleanly(tmp_path, signal_name):
    events_file = tmp_path / "events.jsonl"
    process = start(
        tmp_path,
        "run",
        "x",
        "--scenario",
        "slow",
        "--save",
        "--events-file",
        str(events_file),
        VANTHOR_AUDIT="true",
    )
    try:
        before = wait_for_line(process, "[MODEL] Invoking mock provider")
        started = time.monotonic()
        process.send_signal(getattr(signal, signal_name))
        out, err = process.communicate(timeout=60)
    finally:
        end(process)
    err = before + err
    # Well before the scenario's own three seconds per step, let alone its end.
    assert time.monotonic() - started < 20
    assert process.returncode == 130
    assert "Traceback" not in err and "KeyboardInterrupt" not in err
    assert "[VANTHOR] Interrupted: ending the run" in err
    assert "[CORE] Execution ended: cancelled (cancelled: interrupted by the user (Ctrl-C))" in err
    assert out.strip() == (
        "VANTHOR: execution cancelled (cancelled: interrupted by the user (Ctrl-C))"
    )
    events = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines()]
    assert events[-1]["type"] == "execution.failed" and events[-1]["data"]["state"] == "cancelled"
    assert [e["data"]["to"] for e in events if e["type"] == "execution.state_changed"][-1] == (
        "cancelled"
    )
    assert "session.saved" not in {e["type"] for e in events}
    # The audit record was written, and the turn was not half-saved.
    listed = run_cli(tmp_path, "audit", "list", "--json")
    records = json.loads(listed.stdout)["records"]
    assert [(r["type"], r["data"]) for r in records] == [("run.cancelled", {"source": "interrupt"})]
    assert run_cli(tmp_path, "audit", "verify").returncode == 0
    sessions = run_cli(tmp_path, "sessions", "list", "--json")
    assert json.loads(sessions.stdout)["sessions"] == []


@POSIX_SIGNALS
def test_a_second_ctrl_c_exits_at_once_when_the_clean_ending_is_stuck(tmp_path):
    process = start(tmp_path, str(REPO / "tests" / "helpers" / "stuck_run.py"), script=True)
    try:
        wait_for_line(process, "STUCK")
        started = time.monotonic()
        process.send_signal(signal.SIGINT)
        # The first one can't end this run: its event loop is blocked.
        with pytest.raises(subprocess.TimeoutExpired):
            process.wait(timeout=1.5)
        process.send_signal(signal.SIGINT)
        _out, err = process.communicate(timeout=30)
    finally:
        end(process)
    assert process.returncode == 130 and time.monotonic() - started < 30
    assert "Interrupted again: exiting now" in err and "Traceback" not in err


@POSIX_SIGNALS
@pytest.mark.parametrize("start_delay", [0.0, SLOW_START_SECONDS], ids=["prompt", "slow start"])
def test_a_stop_file_ends_a_run_in_another_process(tmp_path, start_delay):
    """``slow start`` repeats the test with an interpreter that takes longer
    to start than the fixed second this test used to wait (Phase 1, B12).
    With that wait the stop file was there before the run, the run was
    refused as "not started", and the test failed on a correct program."""
    events_file = tmp_path / "events.jsonl"
    process = start(
        tmp_path,
        "run",
        "x",
        "--scenario",
        "slow",
        "--json",
        "--events-file",
        str(events_file),
        **slow_start(tmp_path, start_delay),
    )
    try:
        wait_for_event(process, events_file, E.MODEL_INVOKED)
        stopped = run_cli(tmp_path, "stop")
        assert stopped.returncode == 0
        invoked_when_stopped = count_events(events_file, E.MODEL_INVOKED)
        out, _err = process.communicate(timeout=60)
    finally:
        end(process)
    summary = json.loads(out)
    assert process.returncode == 1
    assert (summary["state"], summary["error_code"]) == ("cancelled", "stopped")
    assert summary["cancelled_by"] == "stop_file"
    # No model call began once the file was there. The one that may be
    # counted late is a call the run had decided on just before: it asks
    # the stop file first and says "invoking" after. This is measured
    # against what the run had done when `stop` returned, and not against
    # a number that assumes `stop` itself was quick.
    invoked = count_events(events_file, E.MODEL_INVOKED)
    assert invoked <= invoked_when_stopped + 1
    # And the summary agrees with the events: a turn the stop ended before
    # its model call is the only one that has no "invoking".
    assert summary["iterations"] <= invoked + 1


def slow_start(tmp_path: Path, seconds: float) -> dict[str, str]:
    """The environment of a child whose interpreter starts ``seconds``
    late: a ``sitecustomize`` on its path, which Python imports before
    anything of VANTHOR's. A loaded machine or a cold disk does the same."""
    if not seconds:
        return {}
    directory = tmp_path / "slow-start"
    directory.mkdir()
    (directory / "sitecustomize.py").write_text(_SLOW_START, encoding="utf-8")
    return {
        "PYTHONPATH": f"{directory}{os.pathsep}{REPO / 'src'}",
        "SLOW_START_SECONDS": str(seconds),
    }


def count_events(events_file: Path, type_: E) -> int:
    """How many events of one type the child has written. A last line that
    is still being written is not an event yet."""
    try:
        text = events_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return 0
    whole = text.splitlines()[: text.count("\n")]
    return sum(1 for line in whole if json.loads(line)["type"] == type_.value)


def wait_for_event(
    process: subprocess.Popen[str], events_file: Path, type_: E, *, seconds: float = 60
) -> None:
    """Until the child's events file holds an event of ``type_``.

    ``--json`` prints no progress lines, so this is how a test knows where
    such a run is. It reads what the run has done. It does not wait a fixed
    time and hope: the deadline is only for a run that never gets there.
    """
    deadline = time.monotonic() + seconds
    while not count_events(events_file, type_):
        if process.poll() is not None:
            assert process.stderr is not None
            raise AssertionError(
                f"the process ended with {process.returncode} before {type_.value}:\n"
                f"{process.stderr.read()}"
            )
        assert time.monotonic() < deadline, f"no {type_.value} within {seconds:g}s"
        time.sleep(0.02)
