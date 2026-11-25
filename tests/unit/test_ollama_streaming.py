"""Ollama streaming: the NDJSON wire format and its defensive edges (ADR-0013).

What every streaming provider must do is in ``tests/contract/``. These tests
cover what only this adapter does, against the same fake server.
"""

import asyncio
import json
import time
from collections.abc import Iterator

import pytest

from tests.conftest import run
from tests.contract import fake_ollama
from tests.contract.fake_http import Reply, ScriptedHttpServer, json_reply
from vanthor.core.errors import InvalidModelResponse, ProviderError
from vanthor.core.messages import Message, Usage
from vanthor.gateway.ollama import OllamaProvider
from vanthor.gateway.provider import ModelRequest, ModelResponse, StopReason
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
from vanthor.tools.builtin.calculator import calculator_tool

CALC = {"operation": "multiply", "a": 25, "b": 17}
REQUEST = ModelRequest(
    model="llama3.2",
    system="Be brief.",
    messages=(Message.user("hi"),),
    tools=(calculator_tool.spec(),),
    max_output_tokens=256,
)


@pytest.fixture
def server() -> Iterator[ScriptedHttpServer]:
    with ScriptedHttpServer() as started:
        yield started


def provider_for(server: ScriptedHttpServer, **options: object) -> OllamaProvider:
    return OllamaProvider(base_url=server.url, **{"timeout_seconds": 5, **options})  # type: ignore[arg-type]


def events_of(server: ScriptedHttpServer, **options: object) -> list[StreamEvent]:
    provider = provider_for(server, **options)

    async def drain() -> list[StreamEvent]:
        return [event async for event in provider.stream(REQUEST)]

    result: list[StreamEvent] = run(drain())
    return result


def collected(server: ScriptedHttpServer, **options: object) -> ModelResponse:
    response: ModelResponse = run(
        collect_stream(provider_for(server, **options).stream(REQUEST), REQUEST.model)
    )
    return response


def raw_lines(*lines: object) -> bytes:
    return b"".join(json.dumps(line).encode("utf-8") + b"\n" for line in lines)


# ------------------------------------------------------------------ wire format
def test_the_request_asks_for_a_stream_and_is_otherwise_the_same(server):
    server.enqueue(fake_ollama.text_reply("hello"), fake_ollama.text_stream("hel", "lo"))
    run(provider_for(server).complete(REQUEST))
    collected(server)

    plain, streamed = (received.json() for received in server.requests)
    assert plain["stream"] is False and streamed["stream"] is True
    assert {**plain, "stream": True} == streamed
    assert server.requests[1].path == "/api/chat"


def test_text_lines_become_text_deltas_between_start_and_stop(server):
    server.enqueue(fake_ollama.text_stream("The res", "ult is", " 425."))
    assert events_of(server) == [
        StreamStart(model="llama3.2"),
        TextDelta(text="The res"),
        TextDelta(text="ult is"),
        TextDelta(text=" 425."),
        StreamUsage(input_tokens=21, output_tokens=7),
        StreamStop(stop_reason=StopReason.END_TURN),
    ]


def test_a_tool_call_line_becomes_a_bracketed_call_with_a_generated_id(server):
    server.enqueue(fake_ollama.tool_call_stream({"name": "calculator", "arguments": CALC}))
    events = events_of(server, id_factory=lambda: "generated-1")
    assert events == [
        StreamStart(model="llama3.2"),
        ToolCallStart(index=0, id="generated-1", name="calculator"),
        ToolCallArgumentsDelta(index=0, fragment=json.dumps(CALC)),
        ToolCallEnd(index=0),
        StreamUsage(input_tokens=21, output_tokens=7),
        # Ollama says "stop". The tool call is what decides (ADR-0011).
        StreamStop(stop_reason=StopReason.TOOL_USE),
    ]


def test_text_before_a_tool_call_and_calls_on_separate_lines(server):
    def call_line(name: str) -> dict[str, object]:
        return fake_ollama.stream_line(
            {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": name}}]}
        )

    server.enqueue(
        fake_ollama.ndjson_reply(
            *fake_ollama.text_lines("Let me ", "check."),
            call_line("first"),
            call_line("second"),
            fake_ollama.done_line(),
        )
    )
    response = collected(server)
    assert response.message.text == "Let me check."
    assert [c.name for c in response.message.tool_calls] == ["first", "second"]
    assert [c.arguments for c in response.message.tool_calls] == [{}, {}]  # no arguments sent
    assert len({c.id for c in response.message.tool_calls}) == 2
    assert response.stop_reason is StopReason.TOOL_USE


def test_a_provider_id_repeated_on_a_later_line_is_replaced(server):
    def call_line(call_id: str) -> dict[str, object]:
        call = {"id": call_id, "function": {"name": "calculator", "arguments": CALC}}
        return fake_ollama.stream_line({"role": "assistant", "content": "", "tool_calls": [call]})

    server.enqueue(
        fake_ollama.ndjson_reply(call_line("same"), call_line("same"), fake_ollama.done_line())
    )
    first, second = collected(server).message.tool_calls
    assert first.id == "same"
    assert second.id != "same" and second.id.startswith("call_")


def test_string_encoded_arguments_are_passed_on_as_text(server):
    server.enqueue(
        fake_ollama.tool_call_stream({"name": "calculator", "arguments": json.dumps(CALC)})
    )
    assert collected(server).message.tool_calls[0].arguments == CALC


def test_the_final_line_carries_stop_reason_usage_and_model(server):
    server.enqueue(
        fake_ollama.ndjson_reply(
            fake_ollama.stream_line(
                {"role": "assistant", "content": "cut"}, model="llama3.2:latest"
            ),
            fake_ollama.done_line(done_reason="length", prompt_eval_count=11, eval_count=256),
        )
    )
    response = collected(server)
    assert response.stop_reason is StopReason.MAX_TOKENS
    assert response.usage == Usage(input_tokens=11, output_tokens=256)
    assert response.model == "llama3.2"  # the requested model, not the server's claim


def test_missing_token_counts_and_model_fall_back_like_complete(server):
    done = fake_ollama.done_line()
    del done["prompt_eval_count"], done["eval_count"], done["done_reason"]
    line = fake_ollama.stream_line({"role": "assistant", "content": "hi"})
    del line["model"]
    server.enqueue(fake_ollama.ndjson_reply(line, done))
    response = collected(server)
    assert response.usage == Usage()
    assert response.model == "llama3.2"  # the requested model
    assert response.stop_reason is StopReason.END_TURN


def test_content_on_the_final_line_is_not_lost(server):
    done = fake_ollama.chat_body({"role": "assistant", "content": " world"})
    server.enqueue(fake_ollama.ndjson_reply(*fake_ollama.text_lines("hello"), done))
    assert collected(server).message.text == "hello world"


def test_a_final_line_without_a_message_is_accepted(server):
    done = fake_ollama.done_line()
    del done["message"]
    server.enqueue(fake_ollama.ndjson_reply(*fake_ollama.text_lines("hi"), done))
    assert collected(server).message.text == "hi"
    # Even as the only line: the stream is well-formed, and it is the runtime
    # that rejects an answer with no text and no tool calls.
    server.enqueue(fake_ollama.ndjson_reply(done))
    assert collected(server).message.text is None


# ----------------------------------------------------------------- line framing
def test_lines_are_reassembled_whatever_the_network_chunking(server):
    body = raw_lines(*fake_ollama.text_lines("The res", "ult is", " 425."), fake_ollama.done_line())
    # Chunks that cut lines in the middle, hold several lines, or are tiny.
    for size in (1, 7, 50, len(body)):
        parts = tuple(body[i : i + size] for i in range(0, len(body), size))
        server.enqueue(Reply(parts=parts))
        assert collected(server).message.text == "The result is 425.", size


def test_blank_lines_and_a_missing_final_newline_are_tolerated(server):
    body = raw_lines(*fake_ollama.text_lines("ok")) + b"\r\n\n" + raw_lines(fake_ollama.done_line())
    server.enqueue(Reply(parts=(body.rstrip(b"\n"),)))
    assert collected(server).message.text == "ok"


def test_a_stream_body_without_chunked_encoding_is_read_the_same_way(server):
    body = raw_lines(*fake_ollama.text_lines("plain ", "body"), fake_ollama.done_line())
    server.enqueue(Reply(body=body), Reply(body=body, omit_length=True))
    assert collected(server).message.text == "plain body"
    assert collected(server).message.text == "plain body"


def test_lines_after_the_final_line_are_ignored(server):
    server.enqueue(
        fake_ollama.ndjson_reply(
            *fake_ollama.text_lines("done"), fake_ollama.done_line(), {"garbage": True}
        )
    )
    assert collected(server).message.text == "done"


def test_text_is_delivered_before_the_stream_has_finished(server):
    # The second line is held back for longer than the test would wait if the
    # adapter buffered the whole body: the first delta must arrive first.
    server.enqueue(
        fake_ollama.ndjson_reply(
            *fake_ollama.text_lines("first", "second"),
            fake_ollama.done_line(),
            part_delay_seconds=0.3,
        )
    )
    provider = provider_for(server)

    async def first_delta_delay() -> float:
        started = time.monotonic()
        stream = provider.stream(REQUEST)
        try:
            async for event in stream:
                if isinstance(event, TextDelta):
                    return time.monotonic() - started
        finally:
            await stream.aclose()
        raise AssertionError("no text arrived")

    # Three parts at 0.3s each make the whole body take about 0.9s.
    assert run(first_delta_delay()) < 0.6


# ------------------------------------------------------------- malformed streams
@pytest.mark.parametrize(
    "lines",
    [
        [b"<html>not json</html>\n"],
        [b"[1, 2, 3]\n"],
        [b'{"message": {"role": "assistant", "content": NaN}, "done": false}\n'],
        [raw_lines({"unexpected": ["shape"]})],
        [raw_lines({"message": "text", "done": False})],
        [raw_lines({"message": {"role": "user", "content": "hi"}, "done": False})],
        [raw_lines({"message": {"role": "assistant", "content": 5}, "done": False})],
        [raw_lines(fake_ollama.stream_line({"role": "assistant", "tool_calls": "nope"}))],
        [raw_lines(fake_ollama.stream_line({"role": "assistant", "tool_calls": [{}]}))],
        [
            raw_lines(
                fake_ollama.stream_line(
                    {"role": "assistant", "tool_calls": [{"function": {"name": "x" * 200}}]}
                )
            )
        ],
        [raw_lines(*fake_ollama.text_lines("ok"), fake_ollama.done_line(done_reason="weird"))],
        # A valid first line does not excuse a broken second one.
        [raw_lines(*fake_ollama.text_lines("ok")), b"{broken\n"],
    ],
    ids=[
        "not-json",
        "not-an-object",
        "nan",
        "wrong-shape",
        "message-not-an-object",
        "wrong-role",
        "content-not-a-string",
        "tool-calls-not-a-list",
        "tool-call-without-function",
        "tool-name-too-long",
        "unknown-done-reason",
        "broken-later-line",
    ],
)
def test_unusable_stream_lines_raise_invalid_model_response(server, lines):
    server.enqueue(Reply(parts=tuple(lines)))
    with pytest.raises(InvalidModelResponse) as caught:
        events_of(server)
    assert "\n" not in caught.value.message


@pytest.mark.parametrize("arguments", [[1, 2, 3], '{"a": 1', "not json", 7])
def test_bad_tool_arguments_are_rejected_when_accumulated(server, arguments):
    server.enqueue(fake_ollama.tool_call_stream({"name": "calculator", "arguments": arguments}))
    with pytest.raises(InvalidModelResponse, match="arguments"):
        collected(server)


def test_an_error_line_mid_stream_is_a_sanitized_provider_error(server):
    server.enqueue(
        fake_ollama.ndjson_reply(
            *fake_ollama.text_lines("partial"), {"error": "model crashed\nFAKE LOG LINE"}
        )
    )
    seen: list[StreamEvent] = []
    provider = provider_for(server)

    async def drain() -> None:
        async for event in provider.stream(REQUEST):
            seen.append(event)

    with pytest.raises(ProviderError) as caught:
        run(drain())
    assert caught.value.retryable is False
    assert "model crashed FAKE LOG LINE" in caught.value.message
    assert "\n" not in caught.value.message
    assert TextDelta(text="partial") in seen  # what arrived first was delivered


# ------------------------------------------------------------ transport failures
def test_a_body_that_ends_without_the_final_line_is_a_retryable_cut(server):
    # A well-formed chunked body (so not a transport error) that simply stops.
    server.enqueue(fake_ollama.ndjson_reply(*fake_ollama.text_lines("The result is ")))
    with pytest.raises(ProviderError, match="before the response was complete") as caught:
        events_of(server)
    assert caught.value.retryable is True


def test_a_connection_dropped_mid_body_is_a_retryable_cut(server):
    server.enqueue(
        fake_ollama.ndjson_reply(*fake_ollama.text_lines("The result is "), cut_after_parts=True)
    )
    with pytest.raises(ProviderError, match="before the response was complete") as caught:
        events_of(server)
    assert caught.value.retryable is True


def test_an_empty_stream_body_is_a_retryable_cut(server):
    server.enqueue(Reply(body=b""))
    with pytest.raises(ProviderError) as caught:
        events_of(server)
    assert caught.value.retryable is True


def test_http_errors_surface_when_the_stream_is_read(server):
    server.enqueue(json_reply({"error": "model 'nope' not found"}, status=404))
    with pytest.raises(ProviderError, match="HTTP 404: model 'nope' not found") as caught:
        events_of(server)
    assert caught.value.retryable is False


def test_a_stream_that_goes_silent_hits_the_socket_timeout(server):
    server.enqueue(
        fake_ollama.ndjson_reply(*fake_ollama.text_lines("partial"), hang_after_parts=True)
    )
    started = time.monotonic()
    with pytest.raises(ProviderError, match="timed out") as caught:
        events_of(server, timeout_seconds=0.3)
    assert caught.value.retryable is True
    assert time.monotonic() - started < 3


def test_a_trickling_stream_cannot_outlive_the_deadline(server):
    # Every read succeeds well inside the socket timeout, so only the overall
    # deadline can stop this.
    lines = fake_ollama.text_lines(*(["x"] * 200))
    server.enqueue(fake_ollama.ndjson_reply(*lines, part_delay_seconds=0.05))
    started = time.monotonic()
    with pytest.raises(ProviderError, match="did not finish responding") as caught:
        events_of(server, timeout_seconds=0.4)
    assert caught.value.retryable is True
    assert time.monotonic() - started < 3


def test_a_stream_larger_than_the_cap_is_rejected(server):
    lines = fake_ollama.text_lines(*(["x" * 100] * 50))
    server.enqueue(fake_ollama.ndjson_reply(*lines, fake_ollama.done_line()))
    with pytest.raises(InvalidModelResponse, match="2000-byte limit"):
        events_of(server, max_response_bytes=2000)


def test_adapter_bugs_do_not_leak_raw_exceptions_from_a_stream(server):
    def broken() -> str:
        raise RuntimeError("bug in the id factory")

    server.enqueue(fake_ollama.tool_call_stream({"name": "calculator", "arguments": CALC}))
    with pytest.raises(ProviderError, match="unexpectedly \\(RuntimeError\\)") as caught:
        events_of(server, id_factory=broken)
    assert caught.value.retryable is False


def test_a_bug_in_the_reader_thread_is_reported_not_lost(server, monkeypatch):
    provider = provider_for(server)

    def broken(*args: object) -> None:
        raise RuntimeError("bug in the reader")

    monkeypatch.setattr(provider, "_read_lines", broken)
    server.enqueue(fake_ollama.text_stream("x"))
    with pytest.raises(ProviderError, match="unexpectedly \\(RuntimeError\\)"):
        run(collect_stream(provider.stream(REQUEST), "m"))


# --------------------------------------------------------------------- abandoning
def test_closing_a_stream_early_stops_the_reader(server):
    # 100 lines at 20ms each would take two seconds to read to the end.
    lines = fake_ollama.text_lines(*(["x"] * 100))
    server.enqueue(
        fake_ollama.ndjson_reply(*lines, fake_ollama.done_line(), part_delay_seconds=0.02)
    )
    provider = provider_for(server)

    async def read_two_then_leave() -> None:
        stream = provider.stream(REQUEST)
        seen = 0
        async for event in stream:
            seen += isinstance(event, TextDelta)
            if seen == 2:
                break
        await stream.aclose()

    started = time.monotonic()
    # asyncio.run() joins the worker thread on the way out, so this returning
    # quickly is the reader noticing it was abandoned.
    run(read_two_then_leave())
    assert time.monotonic() - started < 1


def test_cancelling_the_consumer_stops_the_reader(server):
    lines = fake_ollama.text_lines(*(["x"] * 100))
    server.enqueue(
        fake_ollama.ndjson_reply(*lines, fake_ollama.done_line(), part_delay_seconds=0.02)
    )
    provider = provider_for(server)

    async def scenario() -> None:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.1):
                await collect_stream(provider.stream(REQUEST), "m")

    started = time.monotonic()
    run(scenario())
    assert time.monotonic() - started < 1
