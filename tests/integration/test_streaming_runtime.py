"""The runtime consuming streamed responses (ADR-0013).

Streaming must change how a response arrives and nothing about what happens
to it: the same states, the same budgets, the same tool path. These tests
drive the real runtime with scripted streams.
"""

import asyncio
from collections.abc import AsyncIterator
from decimal import Decimal

import pytest

from tests.conftest import Harness, run
from vanthor.core.errors import InvalidModelResponse, ProviderError
from vanthor.core.messages import ToolCall, Usage
from vanthor.gateway.accounting import ModelPrice, PriceTable
from vanthor.gateway.mock import (
    ArithmeticMockProvider,
    ScriptedMockProvider,
    ScriptedStream,
    final,
    tool_use,
)
from vanthor.gateway.provider import ModelRequest, ModelResponse, StopReason
from vanthor.gateway.routing import Route, RoutingProvider
from vanthor.gateway.streaming import (
    StreamEvent,
    StreamStart,
    StreamStop,
    StreamUsage,
    TextDelta,
    ToolCallArgumentsDelta,
    ToolCallEnd,
    ToolCallStart,
)
from vanthor.observability.events import EventBus, MemorySink
from vanthor.observability.events import EventType as E
from vanthor.runtime.agent import AgentRuntime
from vanthor.runtime.execution import CancellationToken, ExecutionLimits
from vanthor.runtime.state import ExecutionState as S
from vanthor.security.policy import AllowlistPolicy
from vanthor.tools.builtin import builtin_registry

START = StreamStart(model="stream-model")
STOP = StreamStop(stop_reason=StopReason.END_TURN)
DROPPED = ProviderError("connection dropped", retryable=True)
CALC = {"operation": "multiply", "a": 25, "b": 17}


def scripted(*steps: object, **options: object) -> ScriptedMockProvider:
    built = [ScriptedStream(step) if isinstance(step, tuple) else step for step in steps]
    return ScriptedMockProvider(built, **options)  # type: ignore[arg-type]


def deltas(harness: Harness) -> list[str]:
    return [e.data["text"] for e in harness.sink.events if e.type is E.MODEL_DELTA]


def count(harness: Harness, type_: E) -> int:
    return sum(1 for e in harness.sink.events if e.type is type_)


class Generated:
    """A streaming provider whose stream is an async generator the test writes."""

    name = "generated"

    def __init__(self, generator) -> None:
        self._generator = generator
        self.closed = 0
        self.completes = 0

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.completes += 1
        raise AssertionError("complete() must not be used when streaming")

    async def stream(self, request: ModelRequest) -> AsyncIterator[StreamEvent]:
        try:
            async for event in self._generator(request):
                yield event
        finally:
            self.closed += 1


# ------------------------------------------------------------------ happy path
def test_a_streamed_run_ends_exactly_like_a_completed_one():
    plain = Harness(ArithmeticMockProvider())
    streamed = Harness(ArithmeticMockProvider(), stream=True)
    a, b = plain.run(), streamed.run()

    assert b.state is S.COMPLETED and b.result == a.result == "The result is 425."
    assert b.messages == a.messages
    assert (b.iterations, b.tool_calls, b.model_calls) == (
        a.iterations,
        a.tool_calls,
        a.model_calls,
    )
    assert b.usage == a.usage
    # Apart from the deltas, the event stream is the same sequence of types.
    assert [t for t in streamed.sink.types() if t is not E.MODEL_DELTA] == plain.sink.types()
    assert deltas(plain) == []
    assert "".join(deltas(streamed)) == "The result is 425."
    assert len(deltas(streamed)) > 1


def test_deltas_sit_between_invoked_and_responded_in_one_ordered_event_stream():
    harness = Harness(scripted(final("Hello there.")), stream=True)
    harness.run("hi")

    events = harness.sink.events
    assert [e.sequence for e in events] == list(range(len(events)))
    types = [e.type for e in events]
    invoked, responded = types.index(E.MODEL_INVOKED), types.index(E.MODEL_RESPONDED)
    assert set(types[invoked + 1 : responded]) == {E.MODEL_DELTA}
    assert events[invoked].data["stream"] is True
    first = events[invoked + 1]
    assert first.data == {"text": "Hello", "iteration": 1}


def test_without_the_flag_nothing_is_streamed():
    class Spy(ArithmeticMockProvider):
        streams = 0

        async def stream(self, request: ModelRequest) -> AsyncIterator[StreamEvent]:
            self.streams += 1
            async for event in super().stream(request):
                yield event

    provider = Spy()
    harness = Harness(provider)
    assert harness.run().state is S.COMPLETED
    assert provider.streams == 0
    assert deltas(harness) == []
    assert all(e.data["stream"] is False for e in harness.sink.events if e.type is E.MODEL_INVOKED)


def test_a_provider_that_cannot_stream_is_completed_as_before():
    class CompleteOnly:
        name = "complete-only"

        async def complete(self, request: ModelRequest) -> ModelResponse:
            return final("whole answer")

    harness = Harness(CompleteOnly(), stream=True)
    execution = harness.run("hi")
    assert execution.state is S.COMPLETED and execution.result == "whole answer"
    assert deltas(harness) == []
    assert all(e.data["stream"] is False for e in harness.sink.events if e.type is E.MODEL_INVOKED)


def test_tool_call_arguments_are_not_published_and_tools_run_only_after_the_response():
    harness = Harness(ArithmeticMockProvider(), stream=True)
    harness.run()

    types = harness.sink.types()
    first_response = types.index(E.MODEL_RESPONDED)
    # The first turn is a tool call with no text: nothing is published for it.
    assert E.MODEL_DELTA not in types[:first_response]
    assert types.index(E.TOOL_REQUESTED) > first_response
    assert count(harness, E.TOOL_COMPLETED) == 1


def test_text_alongside_a_tool_call_is_streamed_and_the_tool_still_runs():
    call = ToolCall(id="c1", name="calculator", arguments=CALC)
    harness = Harness(
        scripted(tool_use(call, text="Let me work that out."), final("425.")), stream=True
    )
    execution = harness.run()
    assert execution.state is S.COMPLETED and execution.tool_calls == 1
    assert "".join(deltas(harness)) == "Let me work that out.425."
    assert [e.data["iteration"] for e in harness.sink.events if e.type is E.MODEL_DELTA][-1] == 2


def test_empty_text_deltas_are_not_published():
    harness = Harness(
        scripted((START, TextDelta(text=""), TextDelta(text="hi"), STOP)), stream=True
    )
    assert harness.run("x").result == "hi"
    assert deltas(harness) == ["hi"]


def test_the_stream_is_closed_after_a_normal_response():
    async def answer(request: ModelRequest) -> AsyncIterator[StreamEvent]:
        yield START
        yield TextDelta(text="done")
        yield STOP

    provider = Generated(answer)
    assert Harness(provider, stream=True).run("x").result == "done"
    assert (provider.closed, provider.completes) == (1, 0)


# ------------------------------------------------------- partial tool calls
def test_a_tool_call_cut_off_mid_arguments_never_runs():
    cut = (
        START,
        ToolCallStart(index=0, id="c1", name="calculator"),
        ToolCallArgumentsDelta(index=0, fragment='{"operation": "multiply", "a": 25, "b": 17'),
        DROPPED,
    )
    harness = Harness(scripted(cut, final("never reached")), stream=True)
    execution = harness.run()
    assert execution.state is S.FAILED and execution.error_code == "provider_error"
    assert (execution.tool_calls, count(harness, E.TOOL_REQUESTED)) == (0, 0)
    assert execution.result is None


@pytest.mark.parametrize(
    "fragment", ['{"operation": "multiply", "a": 25', "[1, 2]", '{"a": NaN}', "rm -rf /"]
)
def test_streamed_arguments_that_are_not_a_json_object_fail_the_run_closed(fragment):
    broken = (
        START,
        ToolCallStart(index=0, id="c1", name="calculator"),
        ToolCallArgumentsDelta(index=0, fragment=fragment),
        ToolCallEnd(index=0),
        StreamStop(stop_reason=StopReason.TOOL_USE),
    )
    harness = Harness(scripted(broken, final("never reached")), stream=True)
    execution = harness.run()
    assert execution.state is S.FAILED and execution.error_code == "invalid_model_response"
    assert count(harness, E.TOOL_REQUESTED) == 0
    assert count(harness, E.MODEL_RETRY) == 0


def test_a_stream_that_stops_mid_tool_call_is_invalid():
    broken = (START, ToolCallStart(index=0, id="c1", name="calculator"), STOP)
    harness = Harness(scripted(broken), stream=True)
    execution = harness.run()
    assert execution.error_code == "invalid_model_response"
    assert count(harness, E.TOOL_REQUESTED) == 0


def test_a_stream_that_just_ends_is_invalid_even_after_text():
    harness = Harness(scripted((START, TextDelta(text="half an ans"))), stream=True)
    execution = harness.run("x")
    assert execution.state is S.FAILED and execution.error_code == "invalid_model_response"
    assert "without a stop event" in (execution.error_message or "")
    # The text was shown while it arrived, but it never became the result.
    assert deltas(harness) == ["half an ans"]
    assert execution.result is None and len(execution.messages) == 1


def test_a_streamed_response_is_validated_like_any_other():
    empty = (START, STOP)
    truncated = (START, TextDelta(text="cut"), StreamStop(stop_reason=StopReason.MAX_TOKENS))
    tool_use_without_calls = (
        START,
        TextDelta(text="x"),
        StreamStop(stop_reason=StopReason.TOOL_USE),
    )
    for script, code in (
        (empty, "invalid_model_response"),
        (truncated, "output_truncated"),
        (tool_use_without_calls, "invalid_model_response"),
    ):
        execution = Harness(scripted(script), stream=True).run("x")
        assert (execution.state, execution.error_code) == (S.FAILED, code)


# ---------------------------------------------------------------- retries
def test_a_stream_that_fails_before_any_output_is_retried():
    harness = Harness(scripted((START, DROPPED), final("second try")), stream=True)
    execution = harness.run("x")
    assert execution.state is S.COMPLETED and execution.result == "second try"
    assert count(harness, E.MODEL_RETRY) == 1
    assert "".join(deltas(harness)) == "second try"


def test_usage_news_alone_does_not_block_a_retry():
    silent = (START, StreamUsage(input_tokens=40), DROPPED)
    harness = Harness(scripted(silent, final("second try")), stream=True)
    assert harness.run("x").state is S.COMPLETED
    assert count(harness, E.MODEL_RETRY) == 1


def test_a_stream_is_never_retried_once_text_has_been_published():
    cut = (START, TextDelta(text="The answer is "), DROPPED)
    provider = scripted(cut, final("a different answer"))
    harness = Harness(provider, limits=ExecutionLimits(max_provider_retries=5), stream=True)
    execution = harness.run("x")

    assert execution.state is S.FAILED and execution.error_code == "provider_error"
    assert execution.error_message == (
        "the response stream was interrupted after output had started: connection dropped"
    )
    assert count(harness, E.MODEL_RETRY) == 0
    assert len(provider.requests) == 1  # the second answer was never asked for
    assert deltas(harness) == ["The answer is "]


def test_a_stream_is_never_retried_once_a_tool_call_has_started():
    cut = (START, ToolCallStart(index=0, id="c1", name="calculator"), DROPPED)
    provider = scripted(cut, final("never reached"))
    harness = Harness(provider, stream=True)
    assert harness.run("x").state is S.FAILED
    assert (count(harness, E.MODEL_RETRY), len(provider.requests)) == (0, 1)


def test_a_non_retryable_error_mid_stream_keeps_its_own_message():
    cut = (START, TextDelta(text="par"), ProviderError("model crashed", retryable=False))
    execution = Harness(scripted(cut), stream=True).run("x")
    assert (execution.error_code, execution.error_message) == ("provider_error", "model crashed")


def test_the_same_cut_is_retried_when_nothing_was_streamed():
    # complete() showed nobody anything, so the usual retry rule applies.
    cut = (START, TextDelta(text="The answer is "), DROPPED)
    harness = Harness(scripted(cut, final("second try")))
    execution = harness.run("x")
    assert execution.state is S.COMPLETED and execution.result == "second try"
    assert count(harness, E.MODEL_RETRY) == 1


def test_a_router_falls_back_only_while_the_stream_is_silent():
    def router(
        first_route_script: tuple[object, ...],
    ) -> tuple[RoutingProvider, ScriptedMockProvider]:
        backup = ScriptedMockProvider([final("from the backup")])
        return (
            RoutingProvider(
                [Route("primary", scripted(first_route_script), "m"), Route("backup", backup, "m")]
            ),
            backup,
        )

    silent, backup = router((START, DROPPED))
    harness = Harness(silent, stream=True)
    execution = harness.run("x")
    assert execution.state is S.COMPLETED and execution.result == "from the backup"
    assert len(backup.requests) == 1

    talking, backup = router((START, TextDelta(text="From the primary: "), DROPPED))
    harness = Harness(talking, stream=True)
    execution = harness.run("x")
    # Falling back here would splice a second model's answer onto the first's.
    assert execution.state is S.FAILED
    assert len(backup.requests) == 0
    assert "route 'primary'" in (execution.error_message or "")


def test_unexpected_exceptions_from_a_stream_fail_the_run_instead_of_raising():
    async def broken(request: ModelRequest) -> AsyncIterator[StreamEvent]:
        yield START
        raise RuntimeError("adapter bug")

    provider = Generated(broken)
    execution = Harness(provider, stream=True).run("x")
    assert execution.state is S.FAILED and execution.error_code == "provider_error"
    assert "unexpected RuntimeError" in (execution.error_message or "")
    assert provider.closed == 1

    class RaisesOnCall:
        name = "raises-on-call"

        async def complete(self, request: ModelRequest) -> ModelResponse:
            raise AssertionError("unused")

        def stream(self, request: ModelRequest) -> AsyncIterator[StreamEvent]:
            raise InvalidModelResponse("could not even start")

    execution = Harness(RaisesOnCall(), stream=True).run("x")
    assert (execution.state, execution.error_code) == (S.FAILED, "invalid_model_response")


# ------------------------------------------------- cancellation and timeouts
def test_the_cancellation_token_is_honoured_between_stream_events():
    token = CancellationToken()

    async def talk(request: ModelRequest) -> AsyncIterator[StreamEvent]:
        yield START
        yield TextDelta(text="one ")
        token.cancel("operator stop")
        yield TextDelta(text="two ")
        yield TextDelta(text="three")  # must never be asked for
        yield STOP

    provider = Generated(talk)
    harness = Harness(provider, stream=True)
    execution = harness.run("x", cancel=token)

    assert execution.state is S.CANCELLED and execution.error_message == "operator stop"
    assert deltas(harness) == ["one ", "two "]
    assert provider.closed == 1  # the stream was closed, not left open
    assert execution.result is None and len(execution.messages) == 1
    assert count(harness, E.MODEL_RESPONDED) == 0


def test_the_wall_clock_limit_fires_while_a_stream_is_stalled():
    async def stall(request: ModelRequest) -> AsyncIterator[StreamEvent]:
        yield START
        yield TextDelta(text="thinking")
        await asyncio.sleep(60)
        yield STOP

    provider = Generated(stall)
    harness = Harness(provider, limits=ExecutionLimits(timeout_seconds=0.05), stream=True)
    execution = harness.run("x")

    assert execution.state is S.TIMED_OUT and execution.error_code == "timeout"
    assert deltas(harness) == ["thinking"]
    assert provider.closed == 1


def test_the_wall_clock_limit_fires_on_a_stream_that_never_stops_talking():
    async def chatter(request: ModelRequest) -> AsyncIterator[StreamEvent]:
        yield START
        while True:
            yield TextDelta(text=".")
            await asyncio.sleep(0.005)

    provider = Generated(chatter)
    harness = Harness(provider, limits=ExecutionLimits(timeout_seconds=0.1), stream=True)
    execution = harness.run("x")
    assert execution.state is S.TIMED_OUT
    assert 1 <= len(deltas(harness)) < 100
    assert provider.closed == 1


def test_task_cancellation_mid_stream_marks_the_execution_cancelled():
    started = asyncio.Event()

    async def hang(request: ModelRequest) -> AsyncIterator[StreamEvent]:
        yield START
        yield TextDelta(text="partial")
        started.set()
        await asyncio.sleep(60)

    provider = Generated(hang)
    harness = Harness(provider, stream=True)

    async def scenario() -> None:
        task = asyncio.create_task(harness.runtime.run("x"))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(scenario())
    assert harness.sink.events[-1].data["state"] == "cancelled"
    assert provider.closed == 1


def test_the_token_budget_applies_to_a_streamed_response():
    harness = Harness(
        ArithmeticMockProvider(), limits=ExecutionLimits(max_total_tokens=10), stream=True
    )
    execution = harness.run()
    assert execution.state is S.BUDGET_EXHAUSTED and execution.error_code == "max_total_tokens"


# ------------------------------------------------------- usage of a cut stream
def priced(
    provider: ScriptedMockProvider, price: str, *, model: str = "default", **limits: object
) -> tuple[Harness, AgentRuntime]:
    harness = Harness(provider, stream=True)
    table = PriceTable(
        prices=(
            ModelPrice(
                model="stream-model",
                input_per_million=Decimal(price),
                output_per_million=Decimal(price),
            ),
        )
    )
    runtime = AgentRuntime(
        provider=provider,
        registry=builtin_registry(),
        policy=AllowlistPolicy(["calculator"]),
        model=model,
        limits=ExecutionLimits(**limits),  # type: ignore[arg-type]
        events=EventBus([harness.sink]),
        prices=table,
        stream=True,
    )
    return harness, runtime


CUT_WITH_USAGE = (
    START,
    StreamUsage(input_tokens=50),
    TextDelta(text="The answer "),
    StreamUsage(output_tokens=3),
    DROPPED,
)


def test_tokens_reported_before_a_cut_are_counted_but_no_call_is():
    harness, runtime = priced(scripted(CUT_WITH_USAGE), "2")
    execution = runtime.run_sync("x")

    assert execution.state is S.FAILED
    assert execution.usage == Usage(input_tokens=50, output_tokens=3)
    assert execution.model_calls == 0  # no response was received
    (entry,) = execution.ledger.by_model()
    assert (entry.provider, entry.model, entry.unmetered_calls) == ("mock", "stream-model", 1)
    # The counts stop where the stream stopped, so they can't price the call.
    assert execution.cost.total is None
    assert execution.cost.by_model[0].unknown_reason == "usage_missing"
    reported = next(e for e in harness.sink.events if e.type is E.USAGE_REPORTED)
    assert (reported.data["input_tokens"], reported.data["output_tokens"]) == (50, 3)
    assert reported.data["cost"]["total"] is None


def test_a_free_model_stays_free_when_its_stream_is_cut():
    _, runtime = priced(scripted(CUT_WITH_USAGE), "0")
    execution = runtime.run_sync("x")
    assert execution.cost.total == Decimal(0)
    assert execution.usage.total_tokens == 53


def test_a_cut_stream_that_reported_nothing_makes_the_cost_unknown():
    # Ollama reports counts only on the last line, so this is what every cut
    # Ollama stream looks like. Nothing was reported, but something was spent:
    # the cost of a priced model is unknown, never zero (ADR-0012).
    _, runtime = priced(scripted((START, TextDelta(text="par"), DROPPED)), "2")
    execution = runtime.run_sync("x")
    (entry,) = execution.ledger.by_model()
    assert (entry.calls, entry.unmetered_calls, entry.total_tokens) == (0, 1, 0)
    assert execution.usage == Usage()
    assert execution.cost.total is None
    assert execution.cost.unknown[0].unknown_reason == "usage_missing"


def test_a_free_model_stays_free_when_its_stream_is_cut_before_any_usage():
    _, runtime = priced(scripted((START, TextDelta(text="par"), DROPPED)), "0")
    assert runtime.run_sync("x").cost.total == Decimal(0)


def test_a_stream_that_fails_before_it_starts_records_nothing():
    # Nothing arrived and the provider did not say the request was lost in
    # flight (ProviderError.unmetered), so no work can be assumed.
    _, runtime = priced(scripted((DROPPED,)), "2")
    execution = runtime.run_sync("x")
    assert execution.ledger.by_model() == ()
    assert execution.cost.total == Decimal(0)


def test_tokens_of_a_silent_failed_attempt_are_added_to_the_retry():
    silent_cut = (START, StreamUsage(input_tokens=50), DROPPED)
    answer = (
        START,
        TextDelta(text="ok"),
        StreamUsage(input_tokens=50, output_tokens=2),
        STOP,
    )
    harness, runtime = priced(scripted(silent_cut, answer), "2")
    execution = runtime.run_sync("x")

    assert execution.state is S.COMPLETED
    assert execution.usage == Usage(input_tokens=100, output_tokens=2)
    assert execution.model_calls == 1
    assert count(harness, E.MODEL_RETRY) == 1
    # One of the two attempts was only partly metered, so the total is unknown.
    assert execution.cost.total is None


def test_max_cost_fails_closed_after_a_partly_metered_attempt():
    silent_cut = (START, StreamUsage(input_tokens=50), DROPPED)
    answer = (START, TextDelta(text="ok"), StreamUsage(input_tokens=50, output_tokens=2), STOP)
    # The run asks for the model that has the price. Since B10 part A a
    # limited run makes no call to a model without one, and this test would
    # then pass without the attempt it is about ever being made.
    harness, runtime = priced(
        scripted(silent_cut, answer), "2", model="stream-model", max_cost=Decimal(100)
    )
    execution = runtime.run_sync("x")
    assert (execution.state, execution.error_code) == (S.BUDGET_EXHAUSTED, "cost_unknown")
    # The attempt was made and cut, and that is what ended the run.
    assert count(harness, E.MODEL_INVOKED) == 1
    assert execution.usage == Usage(input_tokens=50, output_tokens=0)
    assert "failed after it may have been billed" in (execution.error_message or "")


def test_tokens_seen_before_a_cancellation_are_counted():
    token = CancellationToken()

    async def talk(request: ModelRequest) -> AsyncIterator[StreamEvent]:
        yield START
        yield StreamUsage(input_tokens=30, output_tokens=1)
        token.cancel()
        yield TextDelta(text="one")
        yield STOP

    harness = Harness(Generated(talk), stream=True)
    execution = harness.run("x", cancel=token)
    assert execution.state is S.CANCELLED
    assert execution.usage == Usage(input_tokens=30, output_tokens=1)
    assert execution.model_calls == 0
    assert execution.ledger.by_model()[0].provider == "generated"


def test_a_memory_sink_alone_sees_every_delta_in_order():
    sink = MemorySink()
    runtime = AgentRuntime(
        provider=scripted(final("abcdefghijkl")),
        registry=builtin_registry(),
        policy=AllowlistPolicy(),
        events=EventBus([sink]),
        stream=True,
    )
    runtime.run_sync("x")
    assert [e.data["text"] for e in sink.events if e.type is E.MODEL_DELTA] == [
        "abcde",
        "fghij",
        "kl",
    ]
