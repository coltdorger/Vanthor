"""The OpenAI-compatible adapter's ``stream()``: server-sent events, and every
shape of ADR-0024 section 4.6 a host may send.

For each shape the test is one of two things (section 4.11):

* the accumulated response **equals** what ``complete()`` returns for the same
  answer, or
* the stream ends in the error 4.6 names, **and no tool ran**.

A fake server in this process sends the bytes. Nothing leaves 127.0.0.1.
"""

from __future__ import annotations

import itertools
import json
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest
from pydantic import SecretStr

from tests.conftest import Harness, run
from tests.contract import fake_openai as wire
from tests.contract.fake_http import Reply, ScriptedHttpServer, json_reply
from vanthor.core.errors import InvalidModelResponse, ProviderError, VanthorError
from vanthor.core.messages import Message, ToolCall, Usage
from vanthor.gateway.mock import ScriptedMockProvider, final
from vanthor.gateway.openai_compat import OpenAICompatProvider, StreamingOpenAICompatProvider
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
    collect_stream,
)
from vanthor.runtime.state import ExecutionState
from vanthor.tools.builtin.calculator import calculator_tool

KEY = wire.FAKE_API_KEY
CALC = {"operation": "multiply", "a": 25, "b": 17}
CALC_TEXT = json.dumps(CALC)
OTHER = {"operation": "add", "a": 1, "b": 2}
OTHER_TEXT = json.dumps(OTHER)
REQUEST = ModelRequest(
    model="some/model-1",
    system="Be brief.",
    messages=(Message.user("hi"),),
    tools=(calculator_tool.spec(),),
    max_output_tokens=256,
)
ROLE = wire.chunk({"role": "assistant", "content": ""})
STOP = wire.chunk(finish_reason="stop")
TOOLS = wire.chunk(finish_reason="tool_calls")


@pytest.fixture
def server() -> Iterator[ScriptedHttpServer]:
    with ScriptedHttpServer() as started:
        yield started


def provider_for(server: ScriptedHttpServer, **options: Any) -> StreamingOpenAICompatProvider:
    settings: dict[str, Any] = {"timeout_seconds": 5, "api_key": SecretStr(KEY), **options}
    return StreamingOpenAICompatProvider(name="fake", base_url=f"{server.url}/v1", **settings)


def events_of(server: ScriptedHttpServer, **options: Any) -> list[StreamEvent]:
    provider = provider_for(server, **options)

    async def drain() -> list[StreamEvent]:
        return [event async for event in provider.stream(REQUEST)]

    result: list[StreamEvent] = run(drain())
    return result


def collected(server: ScriptedHttpServer, **options: Any) -> ModelResponse:
    response: ModelResponse = run(
        collect_stream(provider_for(server, **options).stream(REQUEST), REQUEST.model)
    )
    return response


def same_as_whole(server: ScriptedHttpServer, whole: Reply, streamed: Reply) -> ModelResponse:
    """Both forms of one answer give one response."""
    server.enqueue(whole, streamed)
    first: ModelResponse = run(provider_for(server).complete(REQUEST))
    second = collected(server)
    assert first == second
    return second


def no_tool_ran(server: ScriptedHttpServer, reply: Reply) -> None:
    """The same stream through the real runtime: the run fails, and nothing
    of the turn was acted on."""
    server.enqueue(reply, reply)  # a second one, in case the runtime may retry
    harness = Harness(provider_for(server), stream=True)
    execution = harness.run("Calculate 25 multiplied by 17")
    server._server.replies.clear()  # the second one, if the runtime did not retry
    kinds = [event.type.value for event in harness.sink.events]
    assert execution.state is ExecutionState.FAILED, kinds
    assert execution.result is None and execution.tool_calls == 0
    assert not [kind for kind in kinds if kind.startswith("tool.")], kinds
    assert all(not message.tool_calls for message in execution.messages)


def ends_in(
    server: ScriptedHttpServer, reply: Reply, error: type[VanthorError], **options: Any
) -> VanthorError:
    """The stream ends in ``error``, no response exists, and no tool ran."""
    server.enqueue(reply)
    with pytest.raises(error) as caught:
        collected(server, **options)
    assert "\n" not in caught.value.message and KEY not in caught.value.message
    if not options:
        no_tool_ran(server, reply)
    return caught.value


def whole_call(*calls: tuple[str, str, dict[str, Any]]) -> Reply:
    return wire.tool_call_reply(*(wire.tool_call(name, args, cid) for cid, name, args in calls))


# ================================================================ the request
def test_the_request_asks_for_a_stream_with_usage_and_is_otherwise_the_same(server):
    server.enqueue(wire.text_reply("hello"), wire.text_stream("hel", "lo"))
    run(provider_for(server).complete(REQUEST))
    collected(server)
    whole, streamed = (received.json() for received in server.requests)
    assert streamed.pop("stream") is True and whole.pop("stream") is False
    assert streamed.pop("stream_options") == {"include_usage": True}
    assert whole == streamed
    assert server.requests[1].headers["accept"] == "text/event-stream"
    assert server.requests[1].headers["authorization"] == f"Bearer {KEY}"


def test_text_arrives_in_pieces_and_is_the_same_answer(server):
    response = same_as_whole(
        server, wire.text_reply("Hello there."), wire.text_stream("Hel", "lo th", "ere.")
    )
    assert response.message.text == "Hello there."
    assert response.usage == Usage(input_tokens=21, output_tokens=7)
    assert response.model == "some/model-1"

    server.enqueue(wire.text_stream("Hel", "lo"))
    assert events_of(server) == [
        StreamStart(model="some/model-1"),
        TextDelta(text="Hel"),
        TextDelta(text="lo"),
        StreamUsage(input_tokens=21, output_tokens=7),
        StreamStop(stop_reason=StopReason.END_TURN),
    ]


# ============================================== tool calls: the shapes of 4.6
def test_arguments_in_one_piece(server):
    # Some hosts send a whole call in one event.
    streamed = wire.sse_reply(
        ROLE,
        wire.calls_chunk(wire.piece(0, name="calculator", call_id="call_1", arguments=CALC_TEXT)),
        TOOLS,
        wire.usage_chunk(),
        wire.DONE,
    )
    response = same_as_whole(server, whole_call(("call_1", "calculator", CALC)), streamed)
    assert response.message.tool_calls == (
        ToolCall(id="call_1", name="calculator", arguments=CALC),
    )
    assert response.stop_reason is StopReason.TOOL_USE


def test_arguments_in_twenty_pieces(server):
    cuts = [round(i * len(CALC_TEXT) / 20) for i in range(21)]
    fragments = [CALC_TEXT[a:b] for a, b in itertools.pairwise(cuts)]
    assert len(fragments) == 20
    streamed = wire.tool_call_stream("calculator", *fragments, call_id="call_1")
    same_as_whole(server, whole_call(("call_1", "calculator", CALC)), streamed)

    server.enqueue(streamed)
    events = events_of(server)
    # The adapter parses nothing: every fragment is handed on as text.
    assert [e.fragment for e in events if isinstance(e, ToolCallArgumentsDelta)] == fragments
    assert [type(e).__name__ for e in events[-3:]] == ["ToolCallEnd", "StreamUsage", "StreamStop"]
    assert events[1] == ToolCallStart(index=0, id="call_1", name="calculator")


def test_two_calls_interleaved(server):
    a, b = (CALC_TEXT[:10], CALC_TEXT[10:]), (OTHER_TEXT[:7], OTHER_TEXT[7:])
    streamed = wire.sse_reply(
        ROLE,
        wire.calls_chunk(wire.piece(0, name="calculator", call_id="call_a", arguments="")),
        wire.calls_chunk(wire.piece(1, name="calculator", call_id="call_b", arguments="")),
        wire.calls_chunk(wire.piece(0, arguments=a[0])),
        wire.calls_chunk(wire.piece(1, arguments=b[0])),
        # Both in one event, the second call first.
        wire.calls_chunk(wire.piece(1, arguments=b[1]), wire.piece(0, arguments=a[1])),
        TOOLS,
        wire.usage_chunk(),
        wire.DONE,
    )
    whole = whole_call(("call_a", "calculator", CALC), ("call_b", "calculator", OTHER))
    response = same_as_whole(server, whole, streamed)
    assert [call.arguments for call in response.message.tool_calls] == [CALC, OTHER]

    server.enqueue(streamed)
    ends = [e.index for e in events_of(server) if isinstance(e, ToolCallEnd)]
    assert ends == [0, 1]


def test_text_and_then_a_call(server):
    streamed = wire.sse_reply(
        ROLE,
        wire.chunk({"content": "Let me compute."}),
        *wire.tool_call_events("calculator", CALC_TEXT, call_id="call_1"),
        TOOLS,
        wire.usage_chunk(),
        wire.DONE,
    )
    whole = wire.tool_call_reply(
        wire.tool_call("calculator", CALC, "call_1"), content="Let me compute."
    )
    assert same_as_whole(server, whole, streamed).message.text == "Let me compute."


def test_a_host_that_repeats_the_id_and_the_name_on_every_piece_is_the_same_call(server):
    streamed = wire.sse_reply(
        ROLE,
        wire.calls_chunk(
            wire.piece(0, name="calculator", call_id="call_1", arguments=CALC_TEXT[:9])
        ),
        wire.calls_chunk(
            wire.piece(0, name="calculator", call_id="call_1", arguments=CALC_TEXT[9:])
        ),
        TOOLS,
        wire.usage_chunk(),
        wire.DONE,
    )
    same_as_whole(server, whole_call(("call_1", "calculator", CALC)), streamed)


def test_stop_with_calls_is_a_tool_use_in_both_forms(server):
    message = {
        "role": "assistant",
        "content": None,
        "tool_calls": [wire.tool_call("calculator", CALC, "c1")],
    }
    streamed = wire.sse_reply(
        ROLE,
        *wire.tool_call_events("calculator", CALC_TEXT, call_id="c1"),
        STOP,
        wire.usage_chunk(),
        wire.DONE,
    )
    response = same_as_whole(server, json_reply(wire.chat_body(message, "stop")), streamed)
    assert response.stop_reason is StopReason.TOOL_USE


def test_an_id_is_final_before_the_call_starts(server):
    for wire_id in (None, "has space", "x" * 200):
        server.enqueue(wire.tool_call_stream("calculator", CALC_TEXT, call_id=wire_id))
        events = events_of(server, id_factory=lambda: "call_generated")
        assert events[1] == ToolCallStart(index=0, id="call_generated", name="calculator")
    # The same host ID for two calls: the second is replaced, never trusted.
    server.enqueue(
        wire.sse_reply(
            wire.calls_chunk(wire.piece(0, name="calculator", call_id="dup", arguments="{}")),
            wire.calls_chunk(wire.piece(1, name="calculator", call_id="dup", arguments="{}")),
            TOOLS,
            wire.DONE,
        )
    )
    starts = [
        e.id
        for e in events_of(server, id_factory=lambda: "call_generated")
        if isinstance(e, ToolCallStart)
    ]
    assert starts == ["dup", "call_generated"]


# ------------------------------------------- refused, never repaired (4.6)
def test_a_piece_with_no_index_is_refused(server):
    reply = wire.sse_reply(
        ROLE,
        wire.calls_chunk(wire.piece(None, name="calculator", call_id="c1", arguments=CALC_TEXT)),
        TOOLS,
        wire.DONE,
    )
    assert "no index" in ends_in(server, reply, InvalidModelResponse).message
    for index in ("0", -1, True, 1.5):
        piece = wire.piece(0, name="calculator", arguments=CALC_TEXT)
        piece["index"] = index
        server.enqueue(wire.sse_reply(wire.calls_chunk(piece), TOOLS, wire.DONE))
        with pytest.raises(InvalidModelResponse, match="no index"):
            collected(server)


def test_a_call_whose_first_piece_has_no_name_is_refused(server):
    reply = wire.sse_reply(
        ROLE,
        wire.calls_chunk(wire.piece(0, call_id="c1")),
        wire.calls_chunk(wire.piece(0, arguments=CALC_TEXT)),
        TOOLS,
        wire.DONE,
    )
    assert "never named" in ends_in(server, reply, InvalidModelResponse).message


def test_a_fragment_for_an_index_that_was_never_started_is_refused(server):
    reply = wire.sse_reply(
        ROLE,
        *wire.tool_call_events("calculator", CALC_TEXT[:9], call_id="c1"),
        wire.calls_chunk(wire.piece(3, arguments=CALC_TEXT[9:])),
        TOOLS,
        wire.DONE,
    )
    message = ends_in(server, reply, InvalidModelResponse).message
    assert "sent arguments for a tool call that was never named" in message


def test_a_name_that_changes_is_refused(server):
    reply = wire.sse_reply(
        ROLE,
        *wire.tool_call_events("calculator", CALC_TEXT[:9], call_id="c1"),
        wire.calls_chunk(wire.piece(0, name="delete_everything", arguments=CALC_TEXT[9:])),
        TOOLS,
        wire.DONE,
    )
    assert "changed a tool call's name" in ends_in(server, reply, InvalidModelResponse).message


def test_a_second_id_for_the_same_index_is_refused(server):
    reply = wire.sse_reply(
        ROLE,
        *wire.tool_call_events("calculator", CALC_TEXT[:9], call_id="c1"),
        wire.calls_chunk(wire.piece(0, call_id="c2", arguments=CALC_TEXT[9:])),
        TOOLS,
        wire.DONE,
    )
    assert "second id" in ends_in(server, reply, InvalidModelResponse).message
    # Also an ID that arrives after the call was started without one.
    reply = wire.sse_reply(
        ROLE,
        *wire.tool_call_events("calculator", CALC_TEXT[:9], call_id=None),
        wire.calls_chunk(wire.piece(0, call_id="late", arguments=CALC_TEXT[9:])),
        TOOLS,
        wire.DONE,
    )
    assert "second id" in ends_in(server, reply, InvalidModelResponse).message


def test_fragments_that_are_not_text_and_calls_that_are_no_function_are_refused(server):
    piece = wire.piece(0, name="calculator", call_id="c1")
    piece["function"]["arguments"] = CALC
    reply = wire.sse_reply(ROLE, wire.calls_chunk(piece), TOOLS, wire.DONE)
    assert "not JSON text" in ends_in(server, reply, InvalidModelResponse).message
    piece = wire.piece(0, name="calculator", call_id="c1", arguments="{}")
    piece["type"] = "custom"
    reply = wire.sse_reply(ROLE, wire.calls_chunk(piece), TOOLS, wire.DONE)
    assert "not a function call" in ends_in(server, reply, InvalidModelResponse).message


def test_arguments_that_never_form_an_object_are_refused_by_the_accumulator(server):
    for text in ('{"operation": "multiply", "a": 25', "[1, 2]", '"x"'):
        reply = wire.tool_call_stream("calculator", text)
        assert "arguments" in ends_in(server, reply, InvalidModelResponse).message


# ------------------------------------------------- streams that did not finish
def test_a_stream_that_ends_without_done_did_not_finish(server):
    # Everything arrived, the finish_reason and the usage too. Only [DONE] is missing.
    reply = wire.sse_reply(
        ROLE,
        *wire.tool_call_events("calculator", CALC_TEXT, call_id="c1"),
        TOOLS,
        wire.usage_chunk(),
    )
    error = ends_in(server, reply, ProviderError)
    assert isinstance(error, ProviderError)
    assert error.retryable is True and error.unmetered is True
    assert "before the response was complete" in error.message
    # No StreamStop was yielded.
    server.enqueue(reply)
    provider = provider_for(server)
    seen: list[StreamEvent] = []

    async def drain() -> None:
        async for event in provider.stream(REQUEST):
            seen.append(event)

    with pytest.raises(ProviderError):
        run(drain())
    assert seen and not any(isinstance(event, StreamStop) for event in seen)


def test_a_stream_that_ends_in_the_middle_of_a_call(server):
    # The connection drops while the arguments are arriving.
    cut = wire.sse_reply(
        ROLE,
        *wire.tool_call_events("calculator", CALC_TEXT[:12], call_id="c1"),
        cut_after_parts=True,
    )
    error = ends_in(server, cut, ProviderError)
    assert isinstance(error, ProviderError) and error.retryable is True
    # The host says [DONE] while a call is open and no finish_reason came.
    done_early = wire.sse_reply(
        ROLE, *wire.tool_call_events("calculator", CALC_TEXT[:12], call_id="c1"), wire.DONE
    )
    assert "no finish_reason" in ends_in(server, done_early, InvalidModelResponse).message
    # The host finishes with half a call: the accumulator refuses the arguments.
    half = wire.sse_reply(
        ROLE, *wire.tool_call_events("calculator", CALC_TEXT[:12], call_id="c1"), TOOLS, wire.DONE
    )
    assert "arguments" in ends_in(server, half, InvalidModelResponse).message


def test_a_stream_without_a_finish_reason_did_not_finish(server):
    reply = wire.sse_reply(*wire.text_events("Hello"), wire.DONE)
    assert "no finish_reason" in ends_in(server, reply, InvalidModelResponse).message


def test_a_stream_that_goes_on_after_it_finished_is_refused(server):
    reply = wire.sse_reply(
        *wire.text_events("Hello"), STOP, wire.chunk({"content": " more"}), wire.DONE
    )
    assert "continued after" in ends_in(server, reply, InvalidModelResponse).message
    # A second, different ending is refused. The same word again is not a
    # second ending (the test below).
    for second in (wire.chunk(finish_reason="length"), TOOLS):
        reply = wire.sse_reply(*wire.text_events("Hello"), STOP, second, wire.DONE)
        assert "finished twice" in ends_in(server, reply, InvalidModelResponse).message


def test_a_finish_reason_repeated_on_a_later_event_is_the_same_ending(server):
    """Decision 49. Some hosts repeat the finish_reason on the event that
    carries the usage. The answer was generated and billed: refusing it as
    "finished twice" would throw away an answer that is whole."""
    repeated = wire.chunk(finish_reason="stop", usage=dict(wire.USAGE))
    streamed = wire.sse_reply(*wire.text_events("Hel", "lo"), STOP, repeated, wire.DONE)
    response = same_as_whole(server, wire.text_reply("Hello"), streamed)
    assert response.stop_reason is StopReason.END_TURN
    assert response.usage == Usage(input_tokens=21, output_tokens=7)
    # With a tool call, and repeated twice, on events with an empty delta.
    again = wire.chunk({}, finish_reason="tool_calls")
    streamed = wire.sse_reply(
        ROLE,
        *wire.tool_call_events("calculator", CALC_TEXT, call_id="c1"),
        TOOLS,
        again,
        wire.chunk(finish_reason="tool_calls", usage=dict(wire.USAGE)),
        wire.DONE,
    )
    response = same_as_whole(server, whole_call(("c1", "calculator", CALC)), streamed)
    assert response.message.tool_calls == (ToolCall(id="c1", name="calculator", arguments=CALC),)
    # A call's end is said once, however often the reason is repeated.
    server.enqueue(streamed)
    assert [type(e) for e in events_of(server)].count(ToolCallEnd) == 1
    # A repeat that carries text or a piece of a call is not a repeat.
    more = wire.chunk({"content": "more"}, finish_reason="stop")
    reply = wire.sse_reply(*wire.text_events("Hello"), STOP, more, wire.DONE)
    assert "continued after" in ends_in(server, reply, InvalidModelResponse).message


def test_a_tool_call_in_a_stream_cut_at_the_token_limit_is_refused(server):
    """Decision 46, streamed: ``length`` while a call is open. What arrived
    of the arguments may be valid JSON, and the call is still not run."""
    for fragments in ((CALC_TEXT,), ("{}",), ()):
        reply = wire.sse_reply(
            ROLE,
            *wire.tool_call_events("calculator", *fragments, call_id="c1"),
            wire.chunk(finish_reason="length"),
            wire.usage_chunk(),
            wire.DONE,
        )
        error = ends_in(server, reply, InvalidModelResponse)
        assert "output token limit" in error.message
    # Text alone that was cut is the token-limit stop, as in complete().
    reply = wire.sse_reply(
        *wire.text_events("cut off he"),
        wire.chunk(finish_reason="length"),
        wire.usage_chunk(),
        wire.DONE,
    )
    same_as_whole(server, wire.text_reply("cut off he", finish_reason="length"), reply)


def test_a_body_cut_in_the_middle_of_a_line_is_a_closed_stream(server):
    """A connection that drops inside an event leaves half a line. That is
    a cut stream (retryable), not an answer that is "not valid JSON" (never
    retried)."""
    line = wire.sse_line(wire.chunk({"content": "Hello"}))
    for cut in (line[: len(line) // 2], line.rstrip(b"\n"), b"data: [DO", b": keep-al"):
        reply = wire.raw_sse_reply(wire.sse_line(ROLE), cut)
        error = ends_in(server, reply, ProviderError)
        assert isinstance(error, ProviderError)
        assert error.retryable is True and error.unmetered is True
        assert "closed the stream" in error.message
    # The end marker is a whole line also without its line feed.
    whole = wire.raw_sse_reply(
        wire.sse_line(ROLE),
        wire.sse_line(wire.chunk({"content": "Hello"})),
        wire.sse_line(STOP),
        wire.sse_line(wire.usage_chunk()),
        b"data: [DONE]",
    )
    same_as_whole(server, wire.text_reply("Hello"), whole)


def test_an_unreadable_event_keeps_its_text_nowhere_on_the_error(server):
    """As for complete(): no JSONDecodeError, UnicodeDecodeError or
    ValidationError, each of which holds what it refused, is chained."""
    for bad in (
        f"data: {{broken {KEY}\n\n".encode(),
        b"data: \xff\xfe " + KEY.encode() + b"\n\n",
        wire.sse_line(wire.calls_chunk(wire.piece(0, name=f"bad {KEY} " + "x" * 300))),
    ):
        server.enqueue(wire.raw_sse_reply(wire.sse_line(ROLE), bad, wire.sse_line(wire.DONE)))
        with pytest.raises(InvalidModelResponse) as caught:
            collected(server)
        seen: list[BaseException] = []
        each: BaseException | None = caught.value
        while each is not None and each not in seen:
            seen.append(each)
            each = each.__cause__ or each.__context__
        assert len(seen) == 1, seen
        assert KEY not in repr(caught.value) + caught.value.message


def test_an_unknown_finish_reason_and_a_content_filter(server):
    reply = wire.sse_reply(*wire.text_events("Hello"), wire.chunk(finish_reason="eh"), wire.DONE)
    assert "finish_reason" in ends_in(server, reply, InvalidModelResponse).message
    reply = wire.sse_reply(*wire.text_events("He"), wire.chunk(finish_reason="content_filter"))
    error = ends_in(server, reply, ProviderError)
    assert isinstance(error, ProviderError) and error.retryable is False
    reply = wire.sse_reply(ROLE, wire.chunk(finish_reason="tool_calls"), wire.DONE)
    assert "sent no tool call" in ends_in(server, reply, InvalidModelResponse).message


# ============================================================ usage and cost
def test_a_usage_chunk_and_none(server):
    server.enqueue(wire.text_stream("Hello", usage=True), wire.text_stream("Hello", usage=False))
    assert collected(server).usage == Usage(input_tokens=21, output_tokens=7)
    # No usage: zeros, which accounting reads as "not reported". Unknown, never free.
    assert collected(server).usage == Usage()

    server.enqueue(wire.text_stream("Hello", usage=False))
    assert not any(isinstance(event, StreamUsage) for event in events_of(server))


def test_usage_on_the_last_piece_or_on_every_piece(server):
    # A host that puts the counts on the event that carries the finish_reason.
    last = wire.chunk(
        finish_reason="tool_calls", usage={"prompt_tokens": 5, "completion_tokens": 9}
    )
    server.enqueue(
        wire.sse_reply(ROLE, *wire.tool_call_events("calculator", CALC_TEXT), last, wire.DONE)
    )
    events = events_of(server)
    assert [type(e).__name__ for e in events[-3:]] == ["ToolCallEnd", "StreamUsage", "StreamStop"]
    # A host that sends running counts: the latest replaces the earlier.
    server.enqueue(
        wire.sse_reply(
            wire.chunk({"content": "a"}, usage={"prompt_tokens": 5, "completion_tokens": 1}),
            wire.chunk({"content": "b"}, usage={"prompt_tokens": 5, "completion_tokens": 2}),
            wire.chunk(finish_reason="stop", usage=None),
            wire.DONE,
        )
    )
    assert collected(server).usage == Usage(input_tokens=5, output_tokens=2)


# ==================================================== the lines of the stream
def test_comments_and_other_fields_are_skipped(server):
    reply = wire.raw_sse_reply(
        b": OPENROUTER PROCESSING\n\n",
        b"event: message\nid: 7\nretry: 3000\n",
        wire.sse_line(wire.chunk({"role": "assistant", "content": "Hel"})),
        b":\n\n",
        b"data:"
        + json.dumps(wire.chunk({"content": "lo"})).encode()
        + b"\r\n\r\n",  # no space, CRLF
        wire.sse_line(STOP),
        wire.sse_line(wire.usage_chunk()),
        wire.sse_line(wire.DONE),
        b"data: this is after the end and is never read\n\n",
    )
    assert same_as_whole(server, wire.text_reply("Hello"), reply).message.text == "Hello"


def test_a_multi_byte_character_cut_by_a_chunk_boundary_is_one_character(server):
    text = "Grüße, 世界 🙂"
    line = wire.sse_line(wire.chunk({"content": text}))
    assert "ü".encode() in line  # really sent as UTF-8, not as \\u escapes
    for needle in ("ü".encode(), "世".encode(), "🙂".encode()):
        at = line.index(needle) + 1  # inside the character
        reply = wire.raw_sse_reply(
            line[:at],
            line[at:],
            wire.sse_line(STOP),
            wire.sse_line(wire.usage_chunk()),
            wire.sse_line(wire.DONE),
        )
        assert same_as_whole(server, wire.text_reply(text), reply).message.text == text
    # One byte per chunk, the whole stream.
    stream = (
        line + wire.sse_line(STOP) + wire.sse_line(wire.usage_chunk()) + wire.sse_line(wire.DONE)
    )
    reply = wire.raw_sse_reply(*(stream[i : i + 1] for i in range(len(stream))))
    assert same_as_whole(server, wire.text_reply(text), reply).message.text == text


def test_bytes_that_are_not_utf8_are_refused(server):
    reply = wire.raw_sse_reply(b'data: {"choices": [{"delta": {"content": "\xff\xfe"}}]}\n\n')
    assert "UTF-8" in ends_in(server, reply, InvalidModelResponse).message


def test_one_line_larger_than_the_cap_is_refused(server):
    big = wire.sse_line(wire.chunk({"content": "x" * 5000}))
    reply = wire.raw_sse_reply(
        wire.sse_line(ROLE), big, wire.sse_line(STOP), wire.sse_line(wire.DONE)
    )
    error = ends_in(server, reply, InvalidModelResponse, max_line_bytes=1000)
    assert "line longer than 1000 bytes" in error.message
    # Also when the line never ends: the cap is on what is buffered.
    endless = wire.raw_sse_reply(
        *(b"data: " + b"x" * 400 for _ in range(10)), hang_after_parts=True
    )
    error = ends_in(server, endless, InvalidModelResponse, max_line_bytes=1000)
    assert "line longer" in error.message
    # And the whole stream is capped like a whole answer.
    many = wire.sse_reply(*wire.text_events(*["x" * 100] * 50), STOP, wire.DONE)
    error = ends_in(server, many, InvalidModelResponse, max_response_bytes=2000)
    assert "2000-byte limit" in error.message


def test_a_line_that_is_no_event_and_a_data_line_that_is_no_object_are_refused(server):
    for part in (b'{"error": "not an event line"}\n\n', b"hello\n\n", b"datum: 1\n\n"):
        reply = wire.raw_sse_reply(part)
        assert "not an event" in ends_in(server, reply, InvalidModelResponse).message
    for part in (b"data: {not json}\n\n", b"data: [1, 2]\n\n", b'data: {"choices": [{}, {}]}\n\n'):
        reply = wire.raw_sse_reply(part)
        ends_in(server, reply, InvalidModelResponse)
    reply = wire.sse_reply(wire.chunk({"role": "user", "content": "hi"}))
    assert "assistant" in ends_in(server, reply, InvalidModelResponse).message


def test_an_answer_that_is_no_event_stream_is_refused_with_advice(server):
    # A host that ignores "stream": true and answers whole.
    error = ends_in(server, wire.text_reply("hello"), InvalidModelResponse)
    assert 'set "stream": false' in error.message and "application/json" in error.message
    # An error in a 200 body is still reported as what it is.
    error = ends_in(
        server, json_reply({"error": {"message": f"bad {KEY}", "code": 503}}), ProviderError
    )
    assert isinstance(error, ProviderError) and error.retryable is True
    # A status is classified as for complete().
    error = ends_in(server, wire.error_reply(429), ProviderError)
    assert isinstance(error, ProviderError) and error.retryable is True
    error = ends_in(server, wire.error_reply(401, f"wrong key {KEY}"), ProviderError)
    assert isinstance(error, ProviderError) and error.retryable is False


def test_an_error_event_in_the_middle_of_a_stream(server):
    # An aggregator reports the failure of the host behind it as an event.
    failure = {"error": {"code": 502, "message": f"upstream died {KEY}"}, "choices": []}
    reply = wire.sse_reply(*wire.text_events("Hel"), failure)
    error = ends_in(server, reply, ProviderError)
    assert isinstance(error, ProviderError)
    assert error.retryable is True and error.unmetered is True
    assert "upstream died" in error.message and "[redacted]" in error.message


# ====================================================== reasoning, first event
def test_reasoning_is_dropped_and_the_stream_starts_at_the_first_sign_of_life(server):
    for field in ("reasoning_content", "reasoning"):
        reply = wire.sse_reply(
            wire.chunk({"role": "assistant", "content": None, field: "First, 25 x 17 "}),
            wire.chunk({field: "is 425."}),
            wire.chunk({"content": "425."}),
            STOP,
            wire.usage_chunk(),
            wire.DONE,
        )
        response = same_as_whole(server, wire.text_reply("425."), reply)
        assert "First" not in response.model_dump_json()

    # While the model reasons nothing is shown, but the host is alive: the
    # first event is there before any text (ADR-0024, decision 18).
    thinking = wire.sse_reply(
        b": keep-alive\n\n",
        wire.chunk({"reasoning": "hmm"}),
        hang_after_parts=True,
    )
    server.enqueue(thinking)
    provider = provider_for(server, timeout_seconds=30)

    async def first() -> StreamEvent:
        events = provider.stream(REQUEST)
        try:
            return await anext(events)
        finally:
            await events.aclose()

    started = time.monotonic()
    assert run(first()) == StreamStart(model="some/model-1")
    assert time.monotonic() - started < 5


def test_a_comment_line_now_and_then_and_nothing_else_ends_at_the_deadline(server):
    # Each comment is well inside any per-read timeout. Only one deadline for
    # the whole stream ends this.
    reply = wire.raw_sse_reply(*[b": keep-alive\n\n"] * 200, part_delay_seconds=0.05)
    server.enqueue(reply)
    provider = provider_for(server, timeout_seconds=0.6)
    seen: list[StreamEvent] = []

    async def drain() -> None:
        async for event in provider.stream(REQUEST):
            seen.append(event)

    started = time.monotonic()
    with pytest.raises(ProviderError) as caught:
        run(drain())
    assert time.monotonic() - started < 4
    assert caught.value.retryable is True and caught.value.unmetered is True
    # The host was alive, and said nothing useful: a start and no more.
    assert seen == [StreamStart(model="some/model-1")]


def test_a_dripping_stream_is_never_acted_on(server):
    reply = wire.sse_reply(
        ROLE,
        *wire.tool_call_events("calculator", *CALC_TEXT, call_id="c1"),
        TOOLS,
        wire.DONE,
        part_delay_seconds=0.05,
    )
    server.enqueue(reply)
    harness = Harness(provider_for(server, timeout_seconds=0.5), stream=True)
    execution = harness.run("Calculate 25 multiplied by 17")
    kinds = [event.type.value for event in harness.sink.events]
    assert execution.state is ExecutionState.FAILED
    assert execution.tool_calls == 0 and not [k for k in kinds if k.startswith("tool.")]


def threads_left() -> bool:
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if not any(t.name == "vanthor-compat-http" for t in threading.enumerate()):
            return False
        time.sleep(0.01)
    return True


def test_a_consumer_that_leaves_ends_the_connection(server):
    server.enqueue(wire.sse_reply(*wire.text_events("Hello"), hang_after_parts=True))
    provider = provider_for(server, timeout_seconds=30)

    async def leave_early() -> list[StreamEvent]:
        seen = []
        events = provider.stream(REQUEST)
        async for event in events:
            seen.append(event)
            if isinstance(event, TextDelta):
                break
        await events.aclose()
        return seen

    assert run(leave_early())[-1] == TextDelta(text="Hello")
    assert not threads_left()


# ============================================================ a route in a chain
def test_an_endpoint_is_a_route_and_a_silent_one_is_left_at_the_bound(server):
    """Decision 18's duty, against a real socket: a host that accepts the
    request and says nothing is left at the chain's bound, its connection is
    closed, and the backup answers."""
    server.enqueue(Reply(hang=True))
    silent = provider_for(server, timeout_seconds=30)
    backup = ScriptedMockProvider([final("from the backup")], repeat_last=True)
    chain = RoutingProvider(
        [Route("fast", silent, "m1"), Route("backup", backup, "m2")],
        chain="chat",
        first_event_seconds=0.3,
    )
    harness = Harness(chain, stream=True)
    started = time.monotonic()
    execution = harness.run("hello")
    assert execution.state is ExecutionState.COMPLETED and execution.result == "from the backup"
    assert time.monotonic() - started < 5
    assert not threads_left()


def test_a_host_that_only_keeps_the_connection_open_is_alive_for_the_bound(server):
    # Comments for a while, then the answer: longer than the bound, and not left.
    reply = wire.raw_sse_reply(
        *[b": keep-alive\n\n"] * 8,
        *(
            wire.sse_line(event)
            for event in (*wire.text_events("slow but alive"), STOP, wire.usage_chunk(), wire.DONE)
        ),
        part_delay_seconds=0.05,
    )
    server.enqueue(reply)
    chain = RoutingProvider(
        [
            Route("fast", provider_for(server), "m1"),
            Route("backup", ScriptedMockProvider([final("backup")], repeat_last=True), "m2"),
        ],
        chain="chat",
        first_event_seconds=0.2,
    )

    async def collect() -> ModelResponse:
        return await collect_stream(chain.stream(REQUEST), REQUEST.model)

    response: ModelResponse = run(collect())
    assert response.message.text == "slow but alive"
    assert (response.provider, response.route, response.model) == ("compat_fake", "chat/fast", "m1")


def test_an_endpoint_that_does_not_stream_still_answers_a_streamed_run(server):
    # "stream": false in the endpoints file: no stream(), and the answer whole.
    whole = OpenAICompatProvider(name="fake", base_url=f"{server.url}/v1", timeout_seconds=5)
    server.enqueue(
        wire.tool_call_reply(wire.tool_call("calculator", CALC, "call_1")),
        wire.text_reply("The result is 425."),
    )
    harness = Harness(whole, stream=True)
    execution = harness.run("Calculate 25 multiplied by 17")
    assert execution.state is ExecutionState.COMPLETED
    assert execution.result == "The result is 425." and execution.tool_calls == 1
    assert [received.json()["stream"] for received in server.requests] == [False, False]
