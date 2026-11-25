"""The streaming contract (ADR-0013): what every provider with ``stream()`` must do.

Each test runs once per driver that declares ``streams = True``. The central
rule is the first group: the events of a stream, folded by the one shared
accumulator, must be the response ``complete()`` gives for the same scripted
answer. Everything the runtime does after a model answers relies on that.
"""

import json

import pytest

from tests.conftest import Harness, run
from tests.contract.drivers import (
    DRIVERS,
    EXPECTED_RETRYABLE,
    FINAL_ANSWER,
    PARTIAL_TEXT,
    TOOL_ARGUMENTS,
    Failure,
    Malformation,
    ProviderDriver,
    StreamFault,
)
from tests.contract.test_provider_contract import complete, request_for
from vanthor.core.errors import InvalidModelResponse, ProviderError
from vanthor.core.messages import Message, Role, ToolResult
from vanthor.gateway.provider import ModelResponse, StopReason
from vanthor.gateway.streaming import (
    StreamAccumulator,
    StreamEvent,
    StreamingModelProvider,
    StreamStart,
    StreamStop,
    TextDelta,
    ToolCallArgumentsDelta,
    ToolCallEnd,
    ToolCallStart,
)
from vanthor.runtime.state import ExecutionState


def stream_events(driver: ProviderDriver, *messages: Message) -> list[StreamEvent]:
    provider = driver.provider
    assert isinstance(provider, StreamingModelProvider)

    async def drain() -> list[StreamEvent]:
        return [event async for event in provider.stream(request_for(*messages))]

    events: list[StreamEvent] = run(drain())
    return events


def accumulate(events: list[StreamEvent]) -> ModelResponse:
    accumulator = StreamAccumulator("contract-model")
    for event in events:
        accumulator.add(event)
    return accumulator.result()


def comparable(response: ModelResponse) -> dict[str, object]:
    """A response with its tool-call IDs replaced by their position.

    IDs are the one thing two answers to the same question must *not* share
    (they are never reused), so they are compared for shape, not for value.
    """
    data = response.model_dump(mode="json")
    for position, call in enumerate(data["message"]["tool_calls"]):
        assert isinstance(call["id"], str) and call["id"]
        call["id"] = f"<call {position}>"
    return data


# ------------------------------------------------------------- the declaration
def test_every_driver_declares_streaming_truthfully():
    # A driver can't opt its provider out of this file by forgetting the flag.
    for driver_class in DRIVERS:
        with driver_class() as driver:
            assert driver.streams is isinstance(driver.provider, StreamingModelProvider), (
                driver_class.id
            )


# -------------------------------------------- stream == complete, three answers
def test_a_streamed_text_answer_equals_the_completed_one(driver: ProviderDriver):
    completed = complete(driver, Message.user(driver.prime_text_answer()))
    driver.streaming = True
    events = stream_events(driver, Message.user(driver.prime_text_answer()))

    assert comparable(accumulate(events)) == comparable(completed)
    # It really was delivered in pieces, and the pieces are the text.
    deltas = [event.text for event in events if isinstance(event, TextDelta)]
    assert len(deltas) >= 2
    assert "".join(deltas) == completed.message.text


def test_a_streamed_tool_call_equals_the_completed_one(driver: ProviderDriver):
    completed = complete(driver, Message.user(driver.prime_tool_call()))
    driver.streaming = True
    events = stream_events(driver, Message.user(driver.prime_tool_call()))
    streamed = accumulate(events)

    assert comparable(streamed) == comparable(completed)
    assert streamed.stop_reason is StopReason.TOOL_USE
    assert streamed.message.tool_calls[0].arguments == TOOL_ARGUMENTS
    # A fresh ID, as for any other tool call (ADR-0011).
    assert streamed.message.tool_calls[0].id != completed.message.tool_calls[0].id


def test_a_streamed_answer_after_a_tool_result_equals_the_completed_one(driver: ProviderDriver):
    content = json.dumps({**TOOL_ARGUMENTS, "result": 425})

    def answer_after_tool(streamed: bool) -> ModelResponse:
        driver.streaming = streamed
        prompt = driver.prime_tool_call()
        if streamed:
            first = accumulate(stream_events(driver, Message.user(prompt)))
        else:
            first = complete(driver, Message.user(prompt))
        call = first.message.tool_calls[0]
        result = ToolResult(tool_call_id=call.id, tool_name=call.name, content=content)
        driver.prime_answer_after_tool()
        history = (Message.user(prompt), first.message, Message.tool((result,)))
        second = (
            accumulate(stream_events(driver, *history)) if streamed else complete(driver, *history)
        )
        # The tool result reaches the backend on the streaming path too.
        assert driver.tool_results_seen() == [content]
        return second

    completed = answer_after_tool(streamed=False)
    streamed = answer_after_tool(streamed=True)
    assert comparable(streamed) == comparable(completed)
    assert streamed.message.text == FINAL_ANSWER


# ------------------------------------------------------------------- the shape
def test_a_stream_starts_once_stops_once_and_brackets_its_tool_calls(driver: ProviderDriver):
    driver.streaming = True
    events = stream_events(driver, Message.user(driver.prime_tool_call()))

    assert isinstance(events[0], StreamStart)
    assert isinstance(events[-1], StreamStop)
    assert sum(isinstance(event, StreamStart | StreamStop) for event in events) == 2
    starts = [event for event in events if isinstance(event, ToolCallStart)]
    ends = [event for event in events if isinstance(event, ToolCallEnd)]
    assert [event.index for event in starts] == [event.index for event in ends] == [0]
    # The arguments are text until the call has ended. No event carries a
    # parsed, partial arguments object.
    fragments = [event.fragment for event in events if isinstance(event, ToolCallArgumentsDelta)]
    assert json.loads("".join(fragments)) == TOOL_ARGUMENTS


# ---------------------------------------------------------------- failure cases
def test_stream_failures_are_provider_errors_with_the_right_retryability(
    driver: ProviderDriver, failure: Failure
):
    driver.streaming = True
    driver.prime_failure(failure)
    with pytest.raises(ProviderError) as caught:
        stream_events(driver, Message.user("hello"))

    assert caught.value.retryable is EXPECTED_RETRYABLE[failure]
    assert caught.value.message and "\n" not in caught.value.message


def test_unusable_streams_are_invalid_model_responses(
    driver: ProviderDriver, malformation: Malformation
):
    driver.streaming = True
    driver.prime_malformed(malformation)
    with pytest.raises(InvalidModelResponse) as caught:
        accumulate(stream_events(driver, Message.user("hello")))
    assert caught.value.message and "\n" not in caught.value.message


def test_each_stream_fault_raises_the_right_error(
    driver: ProviderDriver, stream_fault: StreamFault
):
    driver.streaming = True
    driver.prime_stream_fault(stream_fault)
    if stream_fault is StreamFault.BAD_TOOL_ARGUMENTS:
        # The stream itself is delivered. It is the accumulator that refuses
        # to turn broken argument text into a tool call.
        with pytest.raises(InvalidModelResponse) as invalid:
            accumulate(stream_events(driver, Message.user("hello")))
        assert invalid.value.message and "\n" not in invalid.value.message
        return
    # A dropped connection is reported as what it is: transient. Whether a
    # retry is still acceptable is the consumer's decision (see the runtime
    # tests below), because only the consumer knows what it has shown.
    with pytest.raises(ProviderError) as cut:
        stream_events(driver, Message.user("hello"))
    assert cut.value.retryable is True
    assert cut.value.message and "\n" not in cut.value.message


# ------------------------------------------------- through the runtime, streamed
def deltas_of(harness: Harness) -> list[str]:
    return [e.data["text"] for e in harness.sink.events if e.type.value == "model.delta"]


def test_the_same_workflow_runs_through_the_runtime_when_streamed(driver: ProviderDriver):
    """The release-gate workflow again, with the runtime consuming streams."""
    driver.streaming = True
    prompt = driver.prime_tool_call()
    driver.prime_answer_after_tool()
    harness = Harness(driver.provider, stream=True)
    execution = harness.run(prompt)

    assert execution.state is ExecutionState.COMPLETED
    assert execution.result == FINAL_ANSWER
    assert (execution.iterations, execution.tool_calls, execution.model_calls) == (2, 1, 2)
    assert [m.role for m in execution.messages] == [
        Role.USER,
        Role.ASSISTANT,
        Role.TOOL,
        Role.ASSISTANT,
    ]
    tool_result = execution.messages[2].tool_results[0]
    assert json.loads(tool_result.content)["result"] == 425
    assert driver.tool_results_seen() == [tool_result.content]
    # The answer was published piece by piece before it was complete.
    assert len(deltas_of(harness)) >= 2
    assert "".join(deltas_of(harness)) == FINAL_ANSWER


def test_the_runtime_retries_a_stream_that_failed_before_any_output(
    driver: ProviderDriver, failure: Failure
):
    driver.streaming = True
    driver.prime_failure(failure)
    harness = Harness(driver.provider, stream=True)
    execution = harness.run("hello")

    retries = [e for e in harness.sink.events if e.type.value == "model.retry"]
    assert execution.state is ExecutionState.FAILED
    assert execution.error_code == "provider_error"
    assert len(retries) == (1 if EXPECTED_RETRYABLE[failure] else 0)
    assert deltas_of(harness) == []


def test_the_runtime_handles_each_stream_fault(driver: ProviderDriver, stream_fault: StreamFault):
    driver.streaming = True
    driver.prime_stream_fault(stream_fault)
    harness = Harness(driver.provider, stream=True)
    execution = harness.run("hello")

    retries = [e for e in harness.sink.events if e.type.value == "model.retry"]
    assert execution.state is ExecutionState.FAILED
    assert execution.result is None
    assert not any(e.type.value == "tool.requested" for e in harness.sink.events)
    if stream_fault is StreamFault.CUT_BEFORE_OUTPUT:
        # Nothing was shown, so it is an ordinary transient failure: retried
        # once (the next scripted reply fails too, so the run still fails).
        assert execution.error_code == "provider_error"
        assert len(retries) == 1
        assert deltas_of(harness) == []
    elif stream_fault is StreamFault.CUT_AFTER_OUTPUT:
        # Text was already published. A retry would start a second answer
        # behind it, so the run fails instead.
        assert execution.error_code == "provider_error"
        assert retries == []
        assert "".join(deltas_of(harness)) == PARTIAL_TEXT
        assert "after output had started" in (execution.error_message or "")
    else:
        assert execution.error_code == "invalid_model_response"
        assert retries == []
