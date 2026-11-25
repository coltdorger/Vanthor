"""The Anthropic adapter's own behavior (ADR-0014).

What every provider must do is in ``tests/contract/``. These tests cover what
only this adapter does: the Messages API wire format, its stop reasons, the
SDK settings it depends on, and how it treats its API key.

Nothing here talks to the network. The real SDK is pointed at a scripted
server on 127.0.0.1, so its request building and response parsing are real.
"""

import json
import sys
from collections.abc import Iterator
from typing import Any

import pytest
from pydantic import SecretStr

from tests.conftest import run
from tests.contract import fake_anthropic as wire
from tests.contract.fake_http import Reply, ScriptedHttpServer, unused_local_url
from vanthor.core.errors import ConfigurationError, InvalidModelResponse, ProviderError
from vanthor.core.messages import MAX_TOKEN_COUNT, Message, ToolCall, ToolResult, Usage
from vanthor.gateway.anthropic import (
    DEFAULT_BASE_URL,
    INSTALL_HINT,
    AnthropicProvider,
    normalize_anthropic_base_url,
)
from vanthor.gateway.provider import ModelRequest, ModelResponse, StopReason
from vanthor.gateway.streaming import (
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
)
from vanthor.tools.builtin.calculator import calculator_tool

KEY = wire.FAKE_API_KEY
CALC = {"operation": "multiply", "a": 25, "b": 17}
REQUEST = ModelRequest(
    model=wire.MODEL,
    system="Be brief.",
    messages=(Message.user("hi"),),
    tools=(calculator_tool.spec(),),
    max_output_tokens=256,
)


@pytest.fixture
def server() -> Iterator[ScriptedHttpServer]:
    with ScriptedHttpServer() as started:
        yield started


def provider_for(server: ScriptedHttpServer, **options: Any) -> AnthropicProvider:
    options.setdefault("timeout_seconds", 5)
    return AnthropicProvider(api_key=KEY, base_url=server.url, **options)


def complete(server: ScriptedHttpServer, request: ModelRequest = REQUEST) -> ModelResponse:
    response = run(provider_for(server).complete(request))
    assert isinstance(response, ModelResponse)
    return response


def events_of(server: ScriptedHttpServer, **options: Any) -> list[StreamEvent]:
    async def drain() -> list[StreamEvent]:
        return [event async for event in provider_for(server, **options).stream(REQUEST)]

    return run(drain())


def stream_error(server: ScriptedHttpServer, **options: Any) -> Exception:
    with pytest.raises((ProviderError, InvalidModelResponse)) as caught:
        events_of(server, **options)
    return caught.value


def complete_error(server: ScriptedHttpServer) -> Exception:
    with pytest.raises((ProviderError, InvalidModelResponse)) as caught:
        complete(server)
    return caught.value


# ------------------------------------------------------------ construction
def test_it_is_a_streaming_provider_named_anthropic():
    provider = AnthropicProvider(api_key=KEY)
    assert isinstance(provider, StreamingModelProvider)
    assert (provider.name, provider.base_url) == ("anthropic", DEFAULT_BASE_URL)


@pytest.mark.parametrize("key", ["", "   ", SecretStr("")])
def test_an_empty_key_is_a_configuration_error(key: str | SecretStr):
    with pytest.raises(ConfigurationError, match="must not be empty"):
        AnthropicProvider(api_key=key)


@pytest.mark.parametrize(
    ("url", "problem"),
    [
        ("file:///etc/passwd", "http:// or https://"),
        ("https://user:pw@api.example.com", "credentials"),
        ("http://api.example.com", "must use https://"),
        ("http://10.0.0.5:8080", "must use https://"),
    ],
)
def test_bad_base_urls_are_rejected(url: str, problem: str):
    with pytest.raises(ConfigurationError, match=problem):
        AnthropicProvider(api_key=KEY, base_url=url)


@pytest.mark.parametrize(
    "url", ["https://gateway.example.com/", "http://127.0.0.1:8080", "http://localhost:1"]
)
def test_https_and_local_http_base_urls_are_accepted(url: str):
    assert normalize_anthropic_base_url(url) == url.rstrip("/")


def test_a_non_positive_timeout_is_rejected():
    with pytest.raises(ConfigurationError, match="timeout"):
        AnthropicProvider(api_key=KEY, timeout_seconds=0)


def test_selecting_the_provider_without_the_sdk_says_how_to_install_it(
    monkeypatch: pytest.MonkeyPatch,
):
    # None in sys.modules makes `import anthropic` raise ImportError, which is
    # exactly what a base install without the extra does.
    monkeypatch.setitem(sys.modules, "anthropic", None)
    with pytest.raises(ConfigurationError) as caught:
        AnthropicProvider(api_key=KEY)
    assert caught.value.message == INSTALL_HINT
    assert "vanthor[anthropic]" in INSTALL_HINT and "uv sync --extra anthropic" in INSTALL_HINT
    assert caught.value.__cause__ is None and caught.value.__context__ is None


# ---------------------------------------------------------------- encoding
def test_the_request_is_a_messages_api_call(server: ScriptedHttpServer):
    server.enqueue(wire.text_reply("ok"))
    complete(server)

    sent = server.last_request
    assert (sent.method, sent.path) == ("POST", "/v1/messages")
    assert sent.headers["authorization"] == f"Bearer {KEY}"
    assert sent.headers["anthropic-version"]
    body = sent.json()
    assert body == {
        "model": wire.MODEL,
        "max_tokens": 256,
        "system": "Be brief.",
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [
            {
                "name": "calculator",
                "description": calculator_tool.description,
                "input_schema": calculator_tool.spec().input_schema,
            }
        ],
    }


def test_nothing_optional_is_sent_that_was_not_asked_for(server: ScriptedHttpServer):
    server.enqueue(wire.text_reply("ok"))
    complete(server, ModelRequest(model=wire.MODEL, messages=(Message.user("hi"),)))
    # No system, no tools, and none of the sampling, thinking or caching
    # parameters this adapter does not support.
    assert server.last_request.json() == {
        "model": wire.MODEL,
        "max_tokens": 1024,
        "messages": [{"role": "user", "content": "hi"}],
    }


def test_a_tool_round_trip_is_encoded_as_tool_use_and_tool_result_blocks(
    server: ScriptedHttpServer,
):
    call_a = ToolCall(id="toolu_a", name="calculator", arguments=CALC)
    call_b = ToolCall(id="toolu_b", name="calculator", arguments={"operation": "add"})
    results = (
        ToolResult(tool_call_id="toolu_a", tool_name="calculator", content='{"result": 425}'),
        ToolResult(
            tool_call_id="toolu_b", tool_name="calculator", content='{"error": "x"}', is_error=True
        ),
    )
    request = ModelRequest(
        model=wire.MODEL,
        system="Be brief.",
        messages=(
            Message.system("Answer in English."),
            Message.user("go"),
            Message.assistant(text="Let me calculate.", tool_calls=(call_a, call_b)),
            Message.tool(results),
            Message.assistant(),  # nothing to say: the API would reject an empty turn
        ),
    )
    server.enqueue(wire.text_reply("ok"))
    complete(server, request)

    body = server.last_request.json()
    # System messages join the top-level instructions.
    assert body["system"] == "Be brief.\n\nAnswer in English."
    assert body["messages"] == [
        {"role": "user", "content": "go"},
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "Let me calculate."},
                {"type": "tool_use", "id": "toolu_a", "name": "calculator", "input": CALC},
                {
                    "type": "tool_use",
                    "id": "toolu_b",
                    "name": "calculator",
                    "input": {"operation": "add"},
                },
            ],
        },
        {
            # Both results in one user turn, each tied to its call.
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "toolu_a",
                    "content": '{"result": 425}',
                    "is_error": False,
                },
                {
                    "type": "tool_result",
                    "tool_use_id": "toolu_b",
                    "content": '{"error": "x"}',
                    "is_error": True,
                },
            ],
        },
    ]


# ---------------------------------------------------------------- decoding
def test_text_blocks_are_joined_and_reasoning_blocks_are_dropped(server: ScriptedHttpServer):
    server.enqueue(
        wire.reply(
            wire.message_body(
                [
                    {"type": "thinking", "thinking": "", "signature": "sig"},
                    {"type": "redacted_thinking", "data": "opaque"},
                    wire.text_block("The result "),
                    wire.text_block("is 425."),
                ]
            )
        )
    )
    response = complete(server)
    assert response.message.text == "The result is 425."
    assert response.stop_reason is StopReason.END_TURN
    assert response.model == wire.MODEL
    assert response.usage == Usage(input_tokens=wire.INPUT_TOKENS, output_tokens=wire.OUTPUT_TOKENS)


def test_cached_input_tokens_count_as_input(server: ScriptedHttpServer):
    usage = {
        "input_tokens": 10,
        "cache_creation_input_tokens": 200,
        "cache_read_input_tokens": 3000,
        "output_tokens": 5,
    }
    server.enqueue(wire.text_reply("ok", usage=usage))
    assert complete(server).usage == Usage(input_tokens=3210, output_tokens=5)


def test_missing_usage_and_model_fall_back_instead_of_failing(server: ScriptedHttpServer):
    body = wire.message_body([wire.text_block("ok")])
    del body["usage"], body["model"]
    server.enqueue(wire.reply(body))
    response = complete(server)
    assert response.usage == Usage() and response.model == wire.MODEL


def test_text_next_to_a_tool_call_is_kept(server: ScriptedHttpServer):
    server.enqueue(
        wire.tool_call_reply(
            wire.text_block("Calculating."), wire.tool_use_block("calculator", CALC)
        )
    )
    response = complete(server)
    assert response.stop_reason is StopReason.TOOL_USE
    assert response.message.text == "Calculating."
    assert response.message.tool_calls == (
        ToolCall(id="toolu_test_0001", name="calculator", arguments=CALC),
    )


def test_an_unusable_or_repeated_tool_call_id_is_replaced(server: ScriptedHttpServer):
    server.enqueue(
        wire.tool_call_reply(
            wire.tool_use_block("calculator", CALC, "toolu_same"),
            wire.tool_use_block("calculator", CALC, "toolu_same"),
            wire.tool_use_block("calculator", CALC, "x" * 200),
        )
    )
    ids = iter(["call_gen_1", "call_gen_2"])
    provider = provider_for(server, id_factory=lambda: next(ids))
    calls = run(provider.complete(REQUEST)).message.tool_calls
    assert [call.id for call in calls] == ["toolu_same", "call_gen_1", "call_gen_2"]


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("end_turn", StopReason.END_TURN),
        ("stop_sequence", StopReason.END_TURN),
        ("max_tokens", StopReason.MAX_TOKENS),
        ("model_context_window_exceeded", StopReason.MAX_TOKENS),
    ],
)
def test_stop_reasons_of_a_text_answer(
    server: ScriptedHttpServer, label: str, expected: StopReason
):
    server.enqueue(wire.text_reply("partial or whole", stop_reason=label))
    assert complete(server).stop_reason is expected


def test_tool_calls_decide_the_stop_reason_whatever_the_label_says(server: ScriptedHttpServer):
    server.enqueue(
        wire.tool_call_reply(wire.tool_use_block("calculator", CALC), stop_reason="end_turn")
    )
    assert complete(server).stop_reason is StopReason.TOOL_USE


def test_a_truncated_response_never_passes_on_its_tool_calls(server: ScriptedHttpServer):
    # The call may be cut off part way through its arguments. Whatever the API
    # put in `input`, it must not reach the runtime as a call to run.
    server.enqueue(
        wire.tool_call_reply(
            wire.text_block("Let me"),
            wire.tool_use_block("calculator", {"operation": "multiply"}),
            stop_reason="max_tokens",
        )
    )
    response = complete(server)
    assert response.stop_reason is StopReason.MAX_TOKENS
    assert response.message.tool_calls == ()
    assert response.message.text == "Let me"


def test_a_refusal_is_a_non_retryable_provider_error(server: ScriptedHttpServer):
    server.enqueue(
        wire.reply(
            wire.message_body(
                [],
                stop_reason="refusal",
                stop_details={"type": "refusal", "category": "cyber", "explanation": "no"},
            )
        )
    )
    error = complete_error(server)
    assert isinstance(error, ProviderError) and error.retryable is False
    assert error.message == "anthropic declined the request (category: cyber)"


def test_a_refusal_without_details_still_reads_well(server: ScriptedHttpServer):
    server.enqueue(wire.text_reply("I can't", stop_reason="refusal"))
    assert complete_error(server).message == "anthropic declined the request"


@pytest.mark.parametrize("label", ["pause_turn", "something_new", None, 7])
def test_unsupported_stop_reasons_are_invalid_responses(server: ScriptedHttpServer, label: Any):
    server.enqueue(wire.text_reply("ok", stop_reason=label))
    error = complete_error(server)
    assert isinstance(error, InvalidModelResponse)
    assert "unsupported stop reason" in error.message


@pytest.mark.parametrize(
    ("body", "problem"),
    [
        (
            wire.message_body([{"type": "server_tool_use", "id": "s", "name": "web_search"}]),
            "block",
        ),
        (wire.message_body([{"type": "text"}]), "text block had no text"),
        (wire.message_body([{"no": "type"}]), "unsupported content block (none)"),
        (wire.message_body([wire.tool_use_block("", CALC)]), "tool call was malformed"),
        (wire.message_body([wire.tool_use_block("calculator", "{}")]), "not a JSON object"),
        (wire.message_body([wire.text_block("x")], role="user"), "not an assistant message"),
        ({**wire.message_body([]), "content": "text"}, "no content list"),
        ({"type": "error", "error": {"type": "api_error", "message": "in a 200"}}, "assistant"),
    ],
)
def test_malformed_bodies_are_invalid_responses(
    server: ScriptedHttpServer, body: dict[str, Any], problem: str
):
    server.enqueue(wire.reply(body))
    error = complete_error(server)
    assert isinstance(error, InvalidModelResponse)
    assert problem in error.message


def test_untrusted_labels_are_cleaned_before_they_are_quoted(server: ScriptedHttpServer):
    server.enqueue(wire.text_reply("ok", stop_reason="evil\n[TOOL] forged line" + "x" * 100))
    message = complete_error(server).message
    assert "\n" not in message and len(message) < 120


# ------------------------------------------------------------------ errors
@pytest.mark.parametrize(
    ("status", "retryable", "hint"),
    [
        (400, False, ""),
        (401, False, "check ANTHROPIC_API_KEY"),
        (403, False, ""),
        (404, False, "VANTHOR_MODEL"),
        (413, False, ""),
        (408, True, ""),
        (429, True, ""),
        (500, True, ""),
        (529, True, ""),
    ],
)
def test_http_errors_are_classified_by_status(
    server: ScriptedHttpServer, status: int, retryable: bool, hint: str
):
    server.enqueue(wire.error_reply(status, "the API's own words"))
    error = complete_error(server)
    assert isinstance(error, ProviderError) and error.retryable is retryable
    assert error.message.startswith(f"anthropic returned HTTP {status}: the API's own words")
    assert hint in error.message


def test_the_sdk_never_retries_by_itself(server: ScriptedHttpServer):
    # The SDK's default is two retries with backoff. With them, a failure
    # would be tried up to three times per runtime attempt, unseen by the
    # event log. A good reply is queued behind the failure to prove it is
    # not reached.
    server.enqueue(wire.error_reply(529), wire.text_reply("should not be reached"))
    error = complete_error(server)
    assert isinstance(error, ProviderError) and error.retryable
    assert len(server.requests) == 1


def test_the_api_can_say_that_a_server_error_is_not_worth_retrying(server: ScriptedHttpServer):
    server.enqueue(wire.error_reply(500, **{"x-should-retry": "false"}))
    error = complete_error(server)
    assert isinstance(error, ProviderError) and error.retryable is False


def test_an_error_page_that_is_not_json_is_still_classified(server: ScriptedHttpServer):
    server.enqueue(Reply(status=502, body=b"<html>Bad Gateway\n</html>", content_type="text/html"))
    error = complete_error(server)
    assert isinstance(error, ProviderError) and error.retryable
    assert error.message == "anthropic returned HTTP 502"


def test_redirects_are_not_followed(server: ScriptedHttpServer):
    elsewhere = unused_local_url()
    server.enqueue(Reply(status=302, headers={"Location": f"{elsewhere}/v1/messages"}))
    error = complete_error(server)
    assert isinstance(error, ProviderError) and error.retryable is False
    assert "HTTP 302" in error.message
    assert len(server.requests) == 1


def test_provider_text_is_cleaned_and_bounded(server: ScriptedHttpServer):
    server.enqueue(wire.error_reply(400, "bad\nrequest\x1b[2J " + "y" * 1000))
    message = complete_error(server).message
    assert "\n" not in message and "\x1b" not in message and len(message) < 400


def test_the_key_is_scrubbed_from_text_the_api_sends_back(server: ScriptedHttpServer):
    # A server that echoes the credential is the worst case for an error message.
    server.enqueue(wire.error_reply(401, f"invalid key {KEY} supplied"))
    error = complete_error(server)
    assert KEY not in error.message and "[redacted]" in error.message


def test_errors_do_not_carry_the_sdk_exception(server: ScriptedHttpServer):
    # The SDK's exception references the request, and the request has the
    # Authorization header. It must not travel with the ProviderError.
    server.enqueue(wire.error_reply(500))
    error = complete_error(server)
    assert error.__cause__ is None and error.__context__ is None

    server.enqueue(wire.sse_reply(wire.message_start(), wire.error_event("overloaded_error")))
    error = stream_error(server)
    assert error.__cause__ is None and error.__context__ is None


def test_the_key_is_not_in_the_repr_or_the_instance_state():
    provider = AnthropicProvider(api_key=KEY)
    assert KEY not in repr(provider) and KEY not in str(provider)
    assert KEY not in repr(vars(provider))


def test_a_slow_body_is_cut_off_by_the_provider_timeout(server: ScriptedHttpServer):
    # Each byte arrives well inside any per-read timeout. Only a bound on the
    # whole call stops this.
    server.enqueue(Reply(body=b" " * 500, drip_seconds=0.05))
    with pytest.raises(ProviderError) as caught:
        run(provider_for(server, timeout_seconds=0.4).complete(REQUEST))
    assert caught.value.retryable and "timed out after 0.4s" in caught.value.message


# ------------------------------------------------- environment is not trusted
def test_sdk_environment_variables_do_not_redirect_or_reauthenticate(
    server: ScriptedHttpServer, monkeypatch: pytest.MonkeyPatch
):
    dead = unused_local_url()
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "all_proxy"):
        monkeypatch.setenv(name, dead)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", dead)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "some-other-token")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "some-other-key")

    server.enqueue(wire.text_reply("ok"))
    assert complete(server).message.text == "ok"
    # The request went to the configured URL with the configured key.
    assert server.last_request.headers["authorization"] == f"Bearer {KEY}"
    assert "x-api-key" not in server.last_request.headers


def test_one_provider_works_across_event_loops(server: ScriptedHttpServer):
    # run_sync starts a new event loop per run. A cached async client would be
    # tied to the first loop and fail on the second.
    provider = provider_for(server)
    server.enqueue(wire.text_reply("one"), wire.text_reply("two"))
    assert run(provider.complete(REQUEST)).message.text == "one"
    assert run(provider.complete(REQUEST)).message.text == "two"


# --------------------------------------------------------------- streaming
def test_a_streamed_request_asks_for_a_stream(server: ScriptedHttpServer):
    server.enqueue(wire.text_stream("ok"))
    events_of(server)
    body = server.last_request.json()
    assert body["stream"] is True
    assert {k: v for k, v in body.items() if k != "stream"}.keys() == {
        "model",
        "max_tokens",
        "system",
        "messages",
        "tools",
    }


def test_stream_events_map_one_to_one(server: ScriptedHttpServer):
    arguments = json.dumps(CALC)
    server.enqueue(
        wire.sse_reply(
            wire.message_start(),
            wire.ping(),
            *wire.text_block_events(0, "Calcu", "lating."),
            *wire.tool_block_events(1, "calculator", "", arguments[:10], arguments[10:]),
            *wire.message_end("tool_use"),
        )
    )
    assert events_of(server) == [
        StreamStart(model=wire.MODEL),
        StreamUsage(input_tokens=wire.INPUT_TOKENS, output_tokens=1),
        TextDelta(text="Calcu"),
        TextDelta(text="lating."),
        StreamUsage(output_tokens=wire.OUTPUT_TOKENS),
        # Tool calls are numbered 0, 1, ... whatever their block index was,
        # and are released once the stop reason is known.
        ToolCallStart(index=0, id="toolu_test_0001", name="calculator"),
        ToolCallArgumentsDelta(index=0, fragment=""),
        ToolCallArgumentsDelta(index=0, fragment=arguments[:10]),
        ToolCallArgumentsDelta(index=0, fragment=arguments[10:]),
        ToolCallEnd(index=0),
        StreamStop(stop_reason=StopReason.TOOL_USE),
    ]


def test_streamed_reasoning_is_dropped_and_cumulative_usage_is_kept(server: ScriptedHttpServer):
    thinking = [
        wire.sse(
            "content_block_start",
            {"index": 0, "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
        ),
        wire.sse(
            "content_block_delta",
            {"index": 0, "delta": {"type": "thinking_delta", "thinking": "hmm"}},
        ),
        wire.sse(
            "content_block_delta",
            {"index": 0, "delta": {"type": "signature_delta", "signature": "sig"}},
        ),
        wire.sse("content_block_stop", {"index": 0}),
    ]
    end = [
        wire.sse(
            "message_delta",
            {
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"input_tokens": 30, "cache_read_input_tokens": 70, "output_tokens": 9},
            },
        ),
        wire.sse("message_stop", {}),
    ]
    server.enqueue(
        wire.sse_reply(wire.message_start(), *thinking, *wire.text_block_events(1, "Hi."), *end)
    )

    async def collect() -> ModelResponse:
        return await collect_stream(provider_for(server).stream(REQUEST), REQUEST.model)

    response = run(collect())
    assert response.message.text == "Hi." and response.message.tool_calls == ()
    assert response.usage == Usage(input_tokens=100, output_tokens=9)


def test_a_truncated_stream_drops_its_unfinished_tool_call(server: ScriptedHttpServer):
    server.enqueue(
        wire.sse_reply(
            wire.message_start(),
            *wire.text_block_events(0, "Let me"),
            *wire.tool_block_events(1, "calculator", '{"operation": "mult'),
            *wire.message_end("max_tokens"),
        )
    )
    events = events_of(server)
    assert not any(
        isinstance(e, ToolCallStart | ToolCallArgumentsDelta | ToolCallEnd) for e in events
    )
    assert events[-1] == StreamStop(stop_reason=StopReason.MAX_TOKENS)


def test_tool_arguments_that_arrive_whole_in_the_block_start_are_kept(server: ScriptedHttpServer):
    start = {"index": 0, "content_block": wire.tool_use_block("calculator", CALC)}
    server.enqueue(
        wire.sse_reply(
            wire.message_start(),
            wire.sse("content_block_start", start),
            wire.sse("content_block_stop", {"index": 0}),
            *wire.message_end("tool_use"),
        )
    )

    async def collect() -> ModelResponse:
        return await collect_stream(provider_for(server).stream(REQUEST), REQUEST.model)

    assert run(collect()).message.tool_calls[0].arguments == CALC


def test_a_refusal_in_a_stream_is_a_non_retryable_provider_error(server: ScriptedHttpServer):
    server.enqueue(
        wire.sse_reply(
            wire.message_start(),
            *wire.text_block_events(0, "I"),
            *wire.message_end("refusal", stop_details={"type": "refusal", "category": "bio"}),
        )
    )
    error = stream_error(server)
    assert isinstance(error, ProviderError) and error.retryable is False
    assert error.message == "anthropic declined the request (category: bio)"


@pytest.mark.parametrize(
    ("error_type", "retryable"),
    [
        ("overloaded_error", True),
        ("api_error", True),
        ("rate_limit_error", True),
        ("invalid_request_error", False),
        ("authentication_error", False),
    ],
)
def test_an_error_event_inside_a_stream_is_classified_by_its_type(
    server: ScriptedHttpServer, error_type: str, retryable: bool
):
    server.enqueue(
        wire.sse_reply(wire.message_start(), wire.error_event(error_type, f"echo {KEY}"))
    )
    error = stream_error(server)
    assert isinstance(error, ProviderError) and error.retryable is retryable
    assert error.message == (
        f"anthropic reported an error during the stream ({error_type}): echo [redacted]"
    )


def test_a_stream_that_goes_silent_is_cut_off_by_the_provider_timeout(server: ScriptedHttpServer):
    server.enqueue(wire.sse_reply(wire.message_start(), hang_after_parts=True))
    error = stream_error(server, timeout_seconds=0.4)
    assert isinstance(error, ProviderError) and error.retryable
    assert "timed out after 0.4s" in error.message


def test_a_slow_stream_is_bounded_as_a_whole(server: ScriptedHttpServer):
    pieces = wire.text_block_events(0, *["x"] * 40, stop=False)
    server.enqueue(wire.sse_reply(wire.message_start(), *pieces, part_delay_seconds=0.05))
    error = stream_error(server, timeout_seconds=0.5)
    assert isinstance(error, ProviderError) and "timed out" in error.message


def test_an_http_error_on_a_streamed_request_is_classified_like_any_other(
    server: ScriptedHttpServer,
):
    server.enqueue(wire.error_reply(529), wire.text_stream("should not be reached"))
    error = stream_error(server)
    assert isinstance(error, ProviderError) and error.retryable
    assert "HTTP 529" in error.message and len(server.requests) == 1


@pytest.mark.parametrize(
    ("events", "problem"),
    [
        (wire.text_block_events(0, "x"), "did not begin with message_start"),
        ([wire.message_start(), wire.message_start()], "started twice"),
        ([wire.message_start(), wire.sse("message_stop", {})], "without a stop reason"),
        ([wire.message_start(), wire.sse("content_block_stop", {"index": 3})], "never started"),
        ([wire.message_start(), wire.sse("content_block_stop", {})], "no block index"),
        (
            [
                wire.message_start(),
                *wire.text_block_events(0, "a"),
                *wire.text_block_events(0, "b"),
            ],
            "same content block twice",
        ),
        (
            [
                wire.message_start(),
                *wire.text_block_events(0, stop=False),
                wire.sse(
                    "content_block_delta",
                    {"index": 0, "delta": {"type": "input_json_delta", "partial_json": "{"}},
                ),
            ],
            "does not fit its block",
        ),
        (
            [
                wire.message_start(),
                wire.sse(
                    "content_block_start",
                    {"index": 0, "content_block": {"type": "server_tool_use", "id": "s"}},
                ),
            ],
            "unsupported content block",
        ),
        (
            [wire.message_start(), *wire.tool_block_events(0, "n" * 200)],
            "tool call was malformed",
        ),
        (
            [wire.message_start(), wire.sse("something_new", {})],
            "unknown event",
        ),
        (
            [wire.message_start(), b"event: content_block_delta\ndata: {not json\n\n"],
            "not valid JSON",
        ),
    ],
)
def test_streams_that_break_the_protocol_are_invalid_responses(
    server: ScriptedHttpServer, events: list[bytes], problem: str
):
    server.enqueue(wire.sse_reply(*events, *wire.message_end("end_turn")))
    error = stream_error(server)
    assert isinstance(error, InvalidModelResponse), error
    assert problem in error.message


def test_walking_away_from_a_stream_closes_it_quietly(server: ScriptedHttpServer):
    server.enqueue(wire.text_stream("one", "two", "three"), wire.text_reply("still works"))
    provider = provider_for(server)

    async def first_delta() -> StreamEvent:
        stream = provider.stream(REQUEST)
        async for event in stream:
            if isinstance(event, TextDelta):
                await stream.aclose()
                return event
        raise AssertionError("no text arrived")

    assert run(first_delta()) == TextDelta(text="one")
    assert run(provider.complete(REQUEST)).message.text == "still works"


def test_a_stream_that_ends_cleanly_but_early_is_a_retryable_cut(server: ScriptedHttpServer):
    server.enqueue(wire.sse_reply(wire.message_start(), *wire.text_block_events(0, "half")))
    error = stream_error(server)
    assert isinstance(error, ProviderError) and error.retryable
    assert "before the response was complete" in error.message


def test_a_tool_use_label_with_no_calls_is_left_for_the_runtime_to_reject(
    server: ScriptedHttpServer,
):
    server.enqueue(wire.text_reply("no call here", stop_reason="tool_use"))
    response = complete(server)
    assert response.stop_reason is StopReason.TOOL_USE and response.message.tool_calls == ()


@pytest.mark.parametrize(
    "delta",
    [
        {"type": "text_delta"},
        {"type": "input_json_delta", "partial_json": 5},
    ],
)
def test_deltas_with_missing_content_are_invalid(server: ScriptedHttpServer, delta: dict[str, Any]):
    block = wire.text_block("") if delta["type"] == "text_delta" else wire.tool_use_block("c", {})
    server.enqueue(
        wire.sse_reply(
            wire.message_start(),
            wire.sse("content_block_start", {"index": 0, "content_block": block}),
            wire.sse("content_block_delta", {"index": 0, "delta": delta}),
            *wire.message_end("end_turn"),
        )
    )
    assert isinstance(stream_error(server), InvalidModelResponse)


def test_citation_deltas_are_ignored(server: ScriptedHttpServer):
    citation = {"type": "citations_delta", "citation": {"type": "char_location"}}
    server.enqueue(
        wire.sse_reply(
            wire.message_start(),
            *wire.text_block_events(0, "cited", stop=False),
            wire.sse("content_block_delta", {"index": 0, "delta": citation}),
            *wire.message_end("end_turn"),
        )
    )
    assert [e.text for e in events_of(server) if isinstance(e, TextDelta)] == ["cited"]


def test_held_tool_arguments_are_bounded(
    server: ScriptedHttpServer, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr("vanthor.gateway.anthropic.DEFAULT_MAX_STREAM_CHARS", 20)
    server.enqueue(
        wire.sse_reply(
            wire.message_start(),
            *wire.tool_block_events(0, "calculator", "x" * 15, "y" * 15),
            *wire.message_end("tool_use"),
        )
    )
    error = stream_error(server)
    assert isinstance(error, InvalidModelResponse) and "20-character limit" in error.message


def test_a_bug_in_the_adapter_becomes_a_non_retryable_provider_error(
    server: ScriptedHttpServer, monkeypatch: pytest.MonkeyPatch
):
    def broken(self: AnthropicProvider, request: ModelRequest) -> dict[str, Any]:
        raise RuntimeError(f"boom {KEY}")

    monkeypatch.setattr(AnthropicProvider, "_encode_request", broken)
    for error in (complete_error(server), stream_error(server)):
        assert isinstance(error, ProviderError) and error.retryable is False
        # The type is named. The exception's own text is not repeated.
        assert error.message == "anthropic adapter failed unexpectedly (RuntimeError)"
    assert server.requests == []


def test_transport_failures_are_classified_by_their_cause():
    import ssl

    import anthropic
    import httpx2

    provider = AnthropicProvider(api_key=KEY)
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")

    def classify(cause: BaseException | None, exc: Exception | None = None) -> ProviderError:
        error = exc or anthropic.APIConnectionError(request=request)
        error.__cause__ = cause
        mapped = provider._map_error(error)
        assert isinstance(mapped, ProviderError)
        return mapped

    certificate = classify(ssl.SSLCertVerificationError("self-signed certificate"))
    assert (
        certificate.retryable is False and "certificate verification failed" in certificate.message
    )

    assert "timed out" in classify(TimeoutError()).message
    assert "timed out" in classify(None, anthropic.APITimeoutError(request=request)).message
    # A stream that breaks while being read raises the HTTP library's own
    # error, which the SDK does not wrap.
    assert "timed out" in classify(None, httpx2.ReadTimeout("slow")).message
    reset = classify(None, httpx2.ReadError("connection reset"))
    assert reset.retryable and reset.message.endswith("failed (ReadError)")

    # Whether an answer may have been produced and lost (ADR-0012): only when
    # the request can have gone out.
    assert certificate.unmetered is False
    assert reset.unmetered is True
    assert classify(None, httpx2.ReadTimeout("slow")).unmetered is True
    assert classify(None, anthropic.APITimeoutError(request=request)).unmetered is True
    assert classify(httpx2.ConnectError("refused")).unmetered is False
    assert classify(httpx2.ConnectTimeout("no route")).unmetered is False
    assert classify(None, httpx2.PoolTimeout("busy")).unmetered is False


# ------------------------------------------------- what an attempt may have cost
def test_a_refused_connection_cost_nothing():
    provider = AnthropicProvider(api_key=KEY, base_url=unused_local_url(), timeout_seconds=5)
    with pytest.raises(ProviderError) as caught:
        run(provider.complete(REQUEST))
    assert caught.value.retryable and caught.value.unmetered is False


def test_a_timeout_after_the_request_went_out_is_unmetered(server: ScriptedHttpServer):
    server.enqueue(Reply(body=b" " * 500, drip_seconds=0.05))
    with pytest.raises(ProviderError) as caught:
        run(provider_for(server, timeout_seconds=0.4).complete(REQUEST))
    assert caught.value.unmetered is True


@pytest.mark.parametrize("status", [400, 401, 429, 500, 529])
def test_an_http_error_status_is_not_unmetered(server: ScriptedHttpServer, status: int):
    # The API answered and said it did not do the work.
    server.enqueue(wire.error_reply(status))
    error = complete_error(server)
    assert isinstance(error, ProviderError) and error.unmetered is False


def test_a_refusal_is_unmetered(server: ScriptedHttpServer):
    # A refusal is a completed response the runtime never receives: the
    # model ran, and its usage goes down with the error.
    server.enqueue(wire.reply(wire.message_body([], stop_reason="refusal")))
    error = complete_error(server)
    assert isinstance(error, ProviderError) and error.unmetered is True


def test_failures_after_a_stream_began_are_unmetered(server: ScriptedHttpServer):
    server.enqueue(
        wire.sse_reply(wire.message_start(), *wire.text_block_events(0, "half")),
        wire.sse_reply(wire.message_start(), wire.error_event("overloaded_error")),
        wire.sse_reply(wire.message_start(), *wire.message_end("refusal")),
        wire.sse_reply(wire.message_start(), hang_after_parts=True),
    )
    for options in ({}, {}, {}, {"timeout_seconds": 0.4}):
        error = stream_error(server, **options)
        assert isinstance(error, ProviderError) and error.unmetered is True, error


def test_an_http_error_on_a_streamed_request_is_not_unmetered(server: ScriptedHttpServer):
    server.enqueue(wire.error_reply(529))
    error = stream_error(server)
    assert isinstance(error, ProviderError) and error.unmetered is False


# ------------------------------------------------- the model that is priced
def test_the_requested_model_is_reported_not_the_one_the_server_names(
    server: ScriptedHttpServer,
):
    # Prices are looked up by this name (ADR-0012). A server that could pick
    # it could pick its own price.
    server.enqueue(
        wire.text_reply("ok", model="some-other-model"),
        wire.sse_reply(
            wire.message_start(model="some-other-model"),
            *wire.text_block_events(0, "ok"),
            *wire.message_end("end_turn"),
        ),
    )
    assert complete(server).model == wire.MODEL
    start = events_of(server)[0]
    assert isinstance(start, StreamStart) and start.model == wire.MODEL


# ------------------------------------------------- absurd token counts
@pytest.mark.parametrize(
    "usage",
    [
        {"input_tokens": MAX_TOKEN_COUNT + 1, "output_tokens": 1},
        {"input_tokens": 1, "output_tokens": MAX_TOKEN_COUNT + 1},
        {"input_tokens": 1, "output_tokens": 10**400},
        # Each count is believable; their sum is not.
        {
            "input_tokens": MAX_TOKEN_COUNT,
            "cache_read_input_tokens": MAX_TOKEN_COUNT,
            "output_tokens": 1,
        },
    ],
)
def test_token_counts_too_large_to_be_real_are_invalid_responses(
    server: ScriptedHttpServer, usage: dict[str, int]
):
    server.enqueue(
        wire.text_reply("ok", usage=usage),
        wire.sse_reply(
            wire.message_start(usage=usage),
            *wire.text_block_events(0, "ok"),
            *wire.message_end("end_turn"),
        ),
    )
    assert isinstance(complete_error(server), InvalidModelResponse)
    assert isinstance(stream_error(server), InvalidModelResponse)


def test_the_largest_believable_token_count_is_accepted(server: ScriptedHttpServer):
    server.enqueue(wire.text_reply("ok", usage={"input_tokens": MAX_TOKEN_COUNT}))
    assert complete(server).usage.input_tokens == MAX_TOKEN_COUNT


# ------------------------------------------------- response size
def test_a_non_positive_response_cap_is_rejected():
    with pytest.raises(ConfigurationError, match="response size cap must be greater than zero"):
        AnthropicProvider(api_key=KEY, max_response_bytes=0)


def test_a_response_that_declares_itself_too_large_is_refused_unread(
    server: ScriptedHttpServer,
):
    server.enqueue(wire.text_reply("x" * 5000))
    with pytest.raises(InvalidModelResponse, match="exceeded the 1000-byte limit"):
        run(provider_for(server, max_response_bytes=1000).complete(REQUEST))


def test_a_response_of_undeclared_length_is_cut_off_at_the_cap(server: ScriptedHttpServer):
    body = json.dumps(wire.message_body([wire.text_block("x" * 5000)])).encode()
    server.enqueue(Reply(body=body, omit_length=True))
    with pytest.raises(InvalidModelResponse, match="exceeded the 1000-byte limit"):
        run(provider_for(server, max_response_bytes=1000).complete(REQUEST))


def test_a_response_at_the_cap_is_accepted(server: ScriptedHttpServer):
    reply = wire.text_reply("ok")
    server.enqueue(reply)
    provider = provider_for(server, max_response_bytes=len(reply.body))
    assert run(provider.complete(REQUEST)).message.text == "ok"


@pytest.mark.parametrize(
    "body",
    [
        b'{"type": "message", "usage": {"input_tokens": NaN}}',
        b'{"type": "message", "content": Infinity}',
        b"[" * 200_000,
    ],
)
def test_json_that_is_not_strict_is_an_invalid_response(server: ScriptedHttpServer, body: bytes):
    # The SDK's own parser accepts NaN and Infinity. The adapter parses the
    # body itself, with the same strict parser every adapter uses.
    server.enqueue(Reply(body=body))
    error = complete_error(server)
    assert isinstance(error, InvalidModelResponse)
    assert error.message == "anthropic response was not valid JSON"
