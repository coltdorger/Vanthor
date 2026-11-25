"""Stream events and the accumulator that turns them into a response (ADR-0013)."""

import json

import pytest

from tests.conftest import run
from vanthor.core.errors import InvalidModelResponse, ProviderError
from vanthor.core.messages import Message, ToolCall, Usage
from vanthor.gateway.mock import (
    MOCK_STREAM_CHUNK_CHARS,
    ArithmeticMockProvider,
    ScriptedMockProvider,
    ScriptedStream,
    final,
    tool_use,
)
from vanthor.gateway.provider import ModelProvider, ModelRequest, ModelResponse, StopReason
from vanthor.gateway.streaming import (
    StreamAccumulator,
    StreamEvent,
    StreamingModelProvider,
    StreamStart,
    StreamStop,
    StreamUsage,
    TextDelta,
    ToolCallArgumentsDelta,
    ToolCallEnd,
    ToolCallStart,
    collect_stream,
    replay_as_stream,
)
from vanthor.tools.builtin.calculator import calculator_tool

START = StreamStart(model="m")
STOP = StreamStop(stop_reason=StopReason.END_TURN)
TOOL_STOP = StreamStop(stop_reason=StopReason.TOOL_USE)


def fold(*events: StreamEvent, **options: int) -> ModelResponse:
    accumulator = StreamAccumulator("requested-model", **options)
    for event in events:
        accumulator.add(event)
    return accumulator.result()


def request(text: str = "hi") -> ModelRequest:
    return ModelRequest(model="m", messages=(Message.user(text),), tools=(calculator_tool.spec(),))


# ------------------------------------------------------------------ accumulating
def test_text_deltas_are_joined_in_order():
    response = fold(START, TextDelta(text="The res"), TextDelta(text="ult is 425."), STOP)
    assert response.message.text == "The result is 425."
    assert response.message.tool_calls == ()
    assert response.stop_reason is StopReason.END_TURN
    assert response.model == "m"


def test_the_requested_model_is_used_when_the_stream_names_none():
    assert fold(StreamStart(), TextDelta(text="x"), STOP).model == "requested-model"
    assert fold(StreamStart(model=""), TextDelta(text="x"), STOP).model == "requested-model"


def test_the_provider_stamp_is_carried_into_the_response():
    assert fold(StreamStart(provider="ollama"), TextDelta(text="x"), STOP).provider == "ollama"
    assert fold(START, TextDelta(text="x"), STOP).provider is None


def test_whitespace_only_text_is_no_text():
    assert fold(START, TextDelta(text="  \n"), STOP).message.text is None


def test_argument_fragments_are_parsed_only_once_the_call_has_ended():
    accumulator = StreamAccumulator("m")
    for event in (
        START,
        ToolCallStart(index=0, id="c1", name="calculator"),
        ToolCallArgumentsDelta(index=0, fragment='{"operation": "mul'),
        ToolCallArgumentsDelta(index=0, fragment='tiply", "a": 25, '),
    ):
        accumulator.add(event)
    # Half a JSON object is in hand. It is not an error yet, and there is no
    # response (and so no tool call) for anyone to act on.
    with pytest.raises(InvalidModelResponse, match="without a stop event"):
        accumulator.result()

    accumulator.add(ToolCallArgumentsDelta(index=0, fragment='"b": 17}'))
    accumulator.add(ToolCallEnd(index=0))
    accumulator.add(TOOL_STOP)
    response = accumulator.result()
    assert response.message.tool_calls == (
        ToolCall(id="c1", name="calculator", arguments={"operation": "multiply", "a": 25, "b": 17}),
    )
    assert response.stop_reason is StopReason.TOOL_USE


def test_interleaved_tool_calls_keep_the_order_they_started_in():
    response = fold(
        START,
        TextDelta(text="Two sums."),
        ToolCallStart(index=1, id="second", name="b"),
        ToolCallStart(index=0, id="first", name="a"),
        ToolCallArgumentsDelta(index=0, fragment='{"x":'),
        ToolCallArgumentsDelta(index=1, fragment='{"y": 2}'),
        ToolCallArgumentsDelta(index=0, fragment=" 1}"),
        ToolCallEnd(index=1),
        ToolCallEnd(index=0),
        TOOL_STOP,
    )
    assert [(c.id, c.arguments) for c in response.message.tool_calls] == [
        ("second", {"y": 2}),
        ("first", {"x": 1}),
    ]
    assert response.message.text == "Two sums."


@pytest.mark.parametrize("fragments", [[], [""], ["  "]])
def test_a_call_with_no_argument_text_has_no_arguments(fragments):
    response = fold(
        START,
        ToolCallStart(index=0, id="c1", name="now"),
        *(ToolCallArgumentsDelta(index=0, fragment=f) for f in fragments),
        ToolCallEnd(index=0),
        TOOL_STOP,
    )
    assert response.message.tool_calls[0].arguments == {}


def test_usage_is_cumulative_and_the_latest_value_wins():
    accumulator = StreamAccumulator("m")
    accumulator.add(START)
    assert accumulator.usage == Usage()
    accumulator.add(StreamUsage(input_tokens=40))
    accumulator.add(StreamUsage(output_tokens=3))
    assert accumulator.usage == Usage(input_tokens=40, output_tokens=3)
    accumulator.add(StreamUsage(output_tokens=9))  # 9 so far, not 9 more
    accumulator.add(TextDelta(text="x"))
    accumulator.add(STOP)
    assert accumulator.result().usage == Usage(input_tokens=40, output_tokens=9)


def test_progress_properties_follow_the_stream():
    accumulator = StreamAccumulator("m")
    assert (accumulator.started, accumulator.has_output, accumulator.stopped) == (False,) * 3
    accumulator.add(StreamStart(model="real", provider="p"))
    accumulator.add(StreamUsage(input_tokens=5))
    # Usage is bookkeeping, not output.
    assert (accumulator.started, accumulator.has_output, accumulator.stopped) == (
        True,
        False,
        False,
    )
    assert (accumulator.model, accumulator.provider) == ("real", "p")
    accumulator.add(TextDelta(text="x"))
    assert accumulator.has_output
    accumulator.add(STOP)
    assert accumulator.stopped


def test_a_started_tool_call_counts_as_output():
    accumulator = StreamAccumulator("m")
    accumulator.add(START)
    accumulator.add(ToolCallStart(index=0, id="c1", name="calculator"))
    assert accumulator.has_output


# --------------------------------------------------------------- malformed streams
@pytest.mark.parametrize(
    ("events", "message"),
    [
        ((TextDelta(text="x"),), "did not begin with a start event"),
        ((START, START), "started twice"),
        ((START, TextDelta(text="x"), STOP, TextDelta(text="y")), "continued after its stop"),
        ((START, STOP, STOP), "continued after its stop"),
        ((START, ToolCallArgumentsDelta(index=0, fragment="{}")), "never started"),
        ((START, ToolCallEnd(index=3)), "never started"),
        (
            (
                START,
                ToolCallStart(index=0, id="a", name="t"),
                ToolCallStart(index=0, id="b", name="t"),
            ),
            "same tool call twice",
        ),
        (
            (
                START,
                ToolCallStart(index=0, id="a", name="t"),
                ToolCallStart(index=1, id="a", name="t"),
            ),
            "reused a tool-call ID",
        ),
        (
            (
                START,
                ToolCallStart(index=0, id="a", name="t"),
                ToolCallEnd(index=0),
                ToolCallArgumentsDelta(index=0, fragment="{}"),
            ),
            "after ending it",
        ),
        (
            (
                START,
                ToolCallStart(index=0, id="a", name="t"),
                ToolCallEnd(index=0),
                ToolCallEnd(index=0),
            ),
            "after ending it",
        ),
        ((START, ToolCallStart(index=0, id="a", name="t"), TOOL_STOP), "middle of a tool call"),
        ((START, "not an event"), "not a stream event"),
    ],
)
def test_a_stream_that_breaks_the_grammar_is_an_invalid_response(events, message):
    with pytest.raises(InvalidModelResponse, match=message):
        fold(*events)


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ('{"a": 1', "not valid JSON"),
        ("not json", "not valid JSON"),
        ('{"a": NaN}', "not valid JSON"),
        ("[" * 100_000, "not valid JSON"),
        ("[1, 2, 3]", "not a JSON object"),
        ('"a string"', "not a JSON object"),
        ("null", "not a JSON object"),
    ],
)
def test_arguments_that_are_not_a_json_object_are_rejected_at_the_end_of_the_call(raw, message):
    accumulator = StreamAccumulator("m")
    accumulator.add(START)
    accumulator.add(ToolCallStart(index=0, id="c1", name="calculator"))
    accumulator.add(ToolCallArgumentsDelta(index=0, fragment=raw))  # accepted as text
    with pytest.raises(InvalidModelResponse, match=message):
        accumulator.add(ToolCallEnd(index=0))


def test_a_stream_with_no_stop_event_is_not_a_response():
    with pytest.raises(InvalidModelResponse, match="without a stop event"):
        fold(START, TextDelta(text="The result is"))
    with pytest.raises(InvalidModelResponse, match="without a stop event"):
        fold()


def test_text_and_arguments_share_one_size_cap():
    assert fold(START, TextDelta(text="12345"), STOP, max_chars=5).message.text == "12345"
    with pytest.raises(InvalidModelResponse, match="5-character limit"):
        fold(START, TextDelta(text="123"), TextDelta(text="456"), STOP, max_chars=5)
    with pytest.raises(InvalidModelResponse, match="5-character limit"):
        fold(
            START,
            TextDelta(text="123"),
            ToolCallStart(index=0, id="c", name="t"),
            ToolCallArgumentsDelta(index=0, fragment='{"a"'),
            max_chars=5,
        )


def test_the_number_of_tool_calls_is_capped():
    events = [START, *(ToolCallStart(index=i, id=f"c{i}", name="t") for i in range(3))]
    with pytest.raises(InvalidModelResponse, match="limit of 2 tool calls"):
        fold(*events, max_tool_calls=2)


def test_events_validate_their_own_fields():
    with pytest.raises(ValueError):
        ToolCallStart(index=0, id="", name="t")
    with pytest.raises(ValueError):
        ToolCallStart(index=-1, id="c", name="t")
    with pytest.raises(ValueError):
        StreamUsage(input_tokens=-1)
    with pytest.raises(ValueError):
        TextDelta(text="x", extra="field")  # type: ignore[call-arg]


# ----------------------------------------------------------------------- replay
RESPONSES = [
    final("The result is 425."),
    tool_use(
        ToolCall(id="c1", name="calculator", arguments={"operation": "add", "a": 1.5, "b": -2})
    ),
    tool_use(
        ToolCall(id="c1", name="a", arguments={}),
        ToolCall(id="c2", name="b", arguments={"nested": {"list": [1, "two", None, True]}}),
        text="Let me check both. ünïcödé ✓",
    ),
    ModelResponse(
        message=Message.assistant(text="cut off"),
        stop_reason=StopReason.MAX_TOKENS,
        usage=Usage(input_tokens=3, output_tokens=1024),
        model="some-model",
        provider="some-provider",
    ),
]


@pytest.mark.parametrize("response", RESPONSES)
@pytest.mark.parametrize("chunk_chars", [None, 1, 3, 1000])
def test_replaying_a_response_accumulates_back_to_it(response, chunk_chars):
    events = list(replay_as_stream(response, chunk_chars=chunk_chars))
    assert fold(*events) == response
    assert isinstance(events[0], StreamStart) and isinstance(events[-1], StreamStop)


def test_replay_chunking_is_deterministic_and_cuts_inside_json():
    response = tool_use(ToolCall(id="c1", name="calculator", arguments={"a": 25, "b": 17}))
    fragments = [
        e.fragment
        for e in replay_as_stream(response, chunk_chars=4)
        if isinstance(e, ToolCallArgumentsDelta)
    ]
    assert fragments == ['{"a"', ": 25", ', "b', '": 1', "7}"]
    with pytest.raises(ValueError):
        json.loads(fragments[0])
    with pytest.raises(ValueError, match="at least 1"):
        list(replay_as_stream(response, chunk_chars=0))


def test_a_whole_replay_has_one_delta_per_part():
    events = list(replay_as_stream(final("The result is 425.")))
    assert [e.text for e in events if isinstance(e, TextDelta)] == ["The result is 425."]


# ---------------------------------------------------------------------- the mocks
def test_the_mocks_are_streaming_providers_and_a_plain_provider_is_not():
    class Plain:
        name = "plain"

        async def complete(self, request: ModelRequest) -> ModelResponse:
            return final("x")

    assert isinstance(ArithmeticMockProvider(), StreamingModelProvider)
    assert isinstance(ScriptedMockProvider([final("x")]), StreamingModelProvider)
    assert isinstance(Plain(), ModelProvider)
    assert not isinstance(Plain(), StreamingModelProvider)


def test_the_arithmetic_mock_streams_its_answer_in_fixed_size_pieces():
    provider = ArithmeticMockProvider()

    async def texts() -> list[str]:
        return [e.text async for e in provider.stream(request("hello")) if isinstance(e, TextDelta)]

    first, second = run(texts()), run(texts())
    assert first == second  # the same pieces every time
    assert all(len(piece) == MOCK_STREAM_CHUNK_CHARS for piece in first[:-1])
    assert "".join(first).startswith("I can only handle simple arithmetic")


def test_collect_stream_is_the_streamed_complete():
    provider = ArithmeticMockProvider()
    streamed = run(collect_stream(provider.stream(request("Calculate 6 times 7")), "m"))
    assert streamed.stop_reason is StopReason.TOOL_USE
    assert streamed.message.tool_calls[0].arguments == {"operation": "multiply", "a": 6, "b": 7}


def test_the_scripted_mock_consumes_one_step_per_call_on_either_path():
    provider = ScriptedMockProvider([final("one"), final("two"), final("three")])
    assert run(provider.complete(request())).message.text == "one"
    assert run(collect_stream(provider.stream(request()), "m")).message.text == "two"
    assert run(provider.complete(request())).message.text == "three"
    assert len(provider.requests) == 3
    with pytest.raises(ProviderError, match="script exhausted"):
        run(collect_stream(provider.stream(request()), "m"))


def test_a_scripted_error_step_is_raised_when_the_stream_is_read():
    provider = ScriptedMockProvider([ProviderError("down", retryable=True)])
    stream = provider.stream(request())  # nothing has happened yet
    with pytest.raises(ProviderError, match="down"):
        run(collect_stream(stream, "m"))


def test_a_scripted_stream_plays_its_events_and_raises_where_scripted():
    cut = ScriptedStream((START, TextDelta(text="par"), ProviderError("dropped", retryable=True)))
    provider = ScriptedMockProvider([cut, cut, ScriptedStream((START, TextDelta(text="ok"), STOP))])

    seen: list[StreamEvent] = []

    async def read() -> None:
        async for event in provider.stream(request()):
            seen.append(event)

    with pytest.raises(ProviderError, match="dropped"):
        run(read())
    assert seen == [START, TextDelta(text="par")]
    # complete() on the same kind of step fails the same way, and a
    # well-formed scripted stream completes.
    with pytest.raises(ProviderError, match="dropped"):
        run(provider.complete(request()))
    assert run(provider.complete(request())).message.text == "ok"


# ----------------------------------------------------- review hardening (L2, L5)
def test_empty_deltas_are_dropped_and_do_not_count_as_output():
    accumulator = StreamAccumulator("m")
    accumulator.add(START)
    accumulator.add(TextDelta(text=""))
    assert not accumulator.has_output
    accumulator.add(ToolCallStart(index=0, id="c1", name="calculator"))
    for _ in range(3):
        accumulator.add(ToolCallArgumentsDelta(index=0, fragment=""))
    accumulator.add(ToolCallEnd(index=0))
    accumulator.add(TOOL_STOP)
    assert accumulator.result().message.tool_calls[0].arguments == {}


def test_the_number_of_events_is_capped():
    # Empty events carry no characters, so the character cap never sees them.
    accumulator = StreamAccumulator("m", max_events=10)
    accumulator.add(START)
    for _ in range(9):
        accumulator.add(TextDelta(text=""))
    with pytest.raises(InvalidModelResponse, match="limit of 10 events"):
        accumulator.add(TextDelta(text=""))


def test_usage_events_count_toward_the_event_cap():
    with pytest.raises(InvalidModelResponse, match="events"):
        fold(START, *[StreamUsage(input_tokens=1)] * 5, STOP, max_events=5)


def test_an_event_built_without_validation_is_an_invalid_response_not_a_crash():
    # Events validate themselves. A provider that skips that (model_construct)
    # must still get the provider contract's error, not a ValidationError.
    unvalidated = ToolCallStart.model_construct(index=0, id="c1", name="")
    accumulator = StreamAccumulator("m")
    for event in (START, unvalidated, ToolCallEnd(index=0), TOOL_STOP):
        accumulator.add(event)
    with pytest.raises(InvalidModelResponse, match="did not fit"):
        accumulator.result()


def test_a_stream_with_no_text_and_no_calls_is_a_response_with_neither():
    # Not an error at this level: the runtime decides that an empty answer is
    # not an answer, exactly as for complete().
    response = fold(START, STOP)
    assert response.message.text is None and response.message.tool_calls == ()
