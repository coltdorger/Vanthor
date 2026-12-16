import asyncio
import json
import threading

import pytest
from pydantic import BaseModel

from tests.conftest import run
from vanthor.core.errors import ToolExecutionError, ToolRegistrationError
from vanthor.tools.base import RiskLevel, Tool, ToolContext
from vanthor.tools.builtin import builtin_registry, calculator_tool
from vanthor.tools.registry import MAX_RESULT_CHARS, ToolRegistry, normalize_output, off_loop

CTX = ToolContext(execution_id="e", tool_call_id="c", user_id="u", workspace_id="w")


class NoArgs(BaseModel):
    pass


def make_tool(name="probe", handler=lambda args, ctx: "ok", **kw) -> Tool:
    return Tool(name=name, description="test tool", args_model=NoArgs, handler=handler, **kw)


def test_duplicate_registration_rejected():
    registry = ToolRegistry([calculator_tool])
    with pytest.raises(ToolRegistrationError, match="already registered"):
        registry.register(calculator_tool)


@pytest.mark.parametrize("name", ["", "Calculator", "has space", "1abc", "a" * 65, "rm;ls"])
def test_invalid_tool_names(name):
    with pytest.raises(ToolRegistrationError):
        make_tool(name=name)


def test_destructive_tools_must_require_approval():
    with pytest.raises(ToolRegistrationError, match="approval"):
        make_tool(risk=RiskLevel.DESTRUCTIVE)
    make_tool(risk=RiskLevel.DESTRUCTIVE, requires_approval=True)


def test_new_tools_register_without_touching_the_runtime():
    registry = builtin_registry()
    registry.register(make_tool())
    assert registry.names() == ["calculator", "probe"]


def test_spec_exposes_json_schema():
    spec = calculator_tool.spec()
    assert spec.name == "calculator"
    assert set(spec.input_schema["required"]) == {"operation", "a", "b"}


def test_validate_unknown_tool():
    outcome = builtin_registry().validate("shell", {}, frozenset({"calculator"}))
    assert (outcome.ok, outcome.error_code) == (False, "unknown_tool")


def test_registered_but_unexposed_tool_is_unknown():
    outcome = builtin_registry().validate("calculator", {}, frozenset())
    assert outcome.error_code == "unknown_tool"


def test_validate_invalid_arguments_lists_problems():
    outcome = builtin_registry().validate(
        "calculator", {"operation": "add", "a": "x"}, frozenset({"calculator"})
    )
    assert outcome.error_code == "invalid_arguments"
    assert (outcome.error or "").startswith("a.") and "b: Field required" in (outcome.error or "")


def test_execute_sync_tool():
    registry = builtin_registry()
    v = registry.validate(
        "calculator", {"operation": "multiply", "a": 6, "b": 7}, frozenset({"calculator"})
    )
    assert v.tool is not None and v.arguments is not None
    outcome = run(registry.execute(v.tool, v.arguments, CTX))
    assert outcome.ok
    assert json.loads(outcome.content)["result"] == 42


def test_execute_async_tool():
    async def handler(args, ctx):
        return {"execution": ctx.execution_id}

    outcome = run(ToolRegistry().execute(make_tool(handler=handler), NoArgs(), CTX))
    assert json.loads(outcome.content) == {"execution": "e"}


def test_expected_tool_error_is_returned_not_raised():
    def handler(args, ctx):
        raise ToolExecutionError("nope")

    outcome = run(ToolRegistry().execute(make_tool(handler=handler), NoArgs(), CTX))
    assert (outcome.ok, outcome.error_code) == (False, "tool_execution_error")
    assert "nope" in outcome.content


def test_unexpected_crash_is_contained_and_not_leaked():
    def handler(args, ctx):
        raise RuntimeError("secret internal detail")

    outcome = run(ToolRegistry().execute(make_tool(handler=handler), NoArgs(), CTX))
    assert outcome.error_code == "tool_crashed"
    assert "secret" not in outcome.content


def test_unserializable_output_is_contained():
    # A handler returning something JSON can't encode is a tool bug. It must
    # become an error outcome, not an exception that escapes the runtime.
    outcome = run(ToolRegistry().execute(make_tool(handler=lambda a, c: {1, 2}), NoArgs(), CTX))
    assert (outcome.ok, outcome.error_code) == (False, "tool_crashed")


def test_tool_timeout():
    async def slow(args, ctx):
        await asyncio.sleep(5)

    tool = make_tool(handler=slow, timeout_seconds=0.05)
    outcome = run(ToolRegistry().execute(tool, NoArgs(), CTX))
    assert outcome.error_code == "tool_timeout"


def test_a_timeout_does_not_say_that_nothing_happened():
    """B11. A synchronous handler runs in a thread that can't be ended: it
    is still running when its caller is told ``tool_timeout``, and what it
    had begun it finishes. The answer has to say so."""
    go_on, finished = threading.Event(), threading.Event()

    def slow(args, ctx):
        go_on.wait(10)
        finished.set()
        return "late"

    async def timed_out():
        tool = make_tool(handler=slow, timeout_seconds=0.05)
        outcome = await ToolRegistry().execute(tool, NoArgs(), CTX)
        still_running = not finished.is_set()
        go_on.set()
        return outcome, still_running

    outcome, still_running = run(timed_out())
    assert outcome.error_code == "tool_timeout" and still_running and finished.is_set()
    message = json.loads(outcome.content)["error"]["message"]
    assert message.startswith("tool timed out after 0.05s")
    assert "had already begun may still be completed" in message and "look at the result" in message


def test_work_that_left_the_loop_runs_in_a_thread_and_is_handed_its_answer_back():
    """B11. ``off_loop`` runs blocking work elsewhere: while nobody has
    stopped waiting, the question it hands the work answers no."""
    loop_thread = threading.get_ident()

    def work(caller_left):
        return threading.get_ident(), caller_left()

    worked_in, left = run(off_loop(work))
    assert worked_in != loop_thread and left is False


def test_work_that_left_the_loop_is_told_when_its_coroutine_tool_timed_out():
    """B11. A coroutine handler is cancelled by the tool's timeout, and
    ``off_loop`` turns that into an answer its thread can ask for. The
    thread is not ended: it is told, and decides."""
    asked, go_on, seen = threading.Event(), threading.Event(), []

    def work(caller_left):
        seen.append(caller_left())
        asked.set()
        assert go_on.wait(10)
        seen.append(caller_left())
        return "late"

    async def handler(args, ctx):
        return await off_loop(work)

    async def timed_out():
        tool = make_tool(handler=handler, timeout_seconds=0.05)
        outcome = await ToolRegistry().execute(tool, NoArgs(), CTX)
        assert asked.is_set()
        go_on.set()
        return outcome

    outcome = run(timed_out())
    assert outcome.error_code == "tool_timeout"
    assert seen == [False, True]


def test_work_that_left_the_loop_is_told_when_the_run_that_waited_was_stopped():
    asked, go_on, seen = threading.Event(), threading.Event(), []

    def work(caller_left):
        asked.set()
        assert go_on.wait(10)
        seen.append(caller_left())

    async def stopped():
        waiting = asyncio.ensure_future(off_loop(work))
        assert await asyncio.to_thread(asked.wait, 10)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        go_on.set()

    run(stopped())
    assert seen == [True]


@pytest.mark.parametrize(
    ("output", "expected"),
    [("hi", {"result": "hi"}), (3, {"result": 3}), (None, {"result": None}), ({"k": 1}, {"k": 1})],
)
def test_normalize_output(output, expected):
    assert json.loads(normalize_output(output)) == expected


def test_large_outputs_are_truncated():
    text = normalize_output("x" * (MAX_RESULT_CHARS * 2))
    assert len(text) <= MAX_RESULT_CHARS
    assert json.loads(text)["truncated"] is True
