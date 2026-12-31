"""The OpenAI-compatible adapter: ``complete()``, the endpoints file, the
factory and the keys (ADR-0024, section 4).

What every provider must do is in ``tests/contract/``. These tests cover what
only this adapter does, against a fake server in this process: no test here
opens a socket to anything but 127.0.0.1.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from tests.conftest import run
from tests.contract import fake_openai as wire
from tests.contract.fake_http import Reply, ScriptedHttpServer, json_reply, unused_local_url
from vanthor.cli import endpoints as endpoints_cli
from vanthor.config.settings import Settings, env_name
from vanthor.context.builder import ContextBuilder
from vanthor.core.errors import ConfigurationError, InvalidModelResponse, ProviderError
from vanthor.core.messages import Message, ToolCall, ToolResult, Usage
from vanthor.gateway import openai_compat
from vanthor.gateway.factory import (
    ProviderConfig,
    RouteConfig,
    build_provider,
    is_provider_name,
)
from vanthor.gateway.ollama import OllamaProvider
from vanthor.gateway.openai_compat import (
    Endpoint,
    OpenAICompatProvider,
    StreamingOpenAICompatProvider,
    build_endpoint_provider,
    endpoint_of,
    load_endpoints,
)
from vanthor.gateway.provider import ModelRequest, ModelResponse, StopReason
from vanthor.gateway.routing import RoutingProvider
from vanthor.gateway.streaming import StreamingModelProvider
from vanthor.tools.builtin.calculator import calculator_tool

KEY = wire.FAKE_API_KEY
chain_of, everything_in = wire.chain_of, wire.everything_in
CALC = {"operation": "multiply", "a": 25, "b": 17}
REQUEST = ModelRequest(
    model="some/model-1",
    system="Be brief.",
    messages=(Message.user("hi"),),
    tools=(calculator_tool.spec(),),
    max_output_tokens=256,
)
EXAMPLES = Path(__file__).resolve().parents[2] / "docs" / "examples"


@pytest.fixture
def server() -> Iterator[ScriptedHttpServer]:
    with ScriptedHttpServer() as started:
        yield started


def provider_for(server: ScriptedHttpServer, **options: Any) -> StreamingOpenAICompatProvider:
    settings: dict[str, Any] = {"timeout_seconds": 5, "api_key": SecretStr(KEY), **options}
    return StreamingOpenAICompatProvider(name="fake", base_url=f"{server.url}/v1", **settings)


def complete(server: ScriptedHttpServer, request: ModelRequest = REQUEST, **options: Any) -> Any:
    return run(provider_for(server, **options).complete(request))


def refused(server: ScriptedHttpServer, reply: Reply, **options: Any) -> InvalidModelResponse:
    server.enqueue(reply)
    with pytest.raises(InvalidModelResponse) as caught:
        complete(server, **options)
    assert "\n" not in caught.value.message and KEY not in caught.value.message
    return caught.value


def failed(server: ScriptedHttpServer, reply: Reply, **options: Any) -> ProviderError:
    server.enqueue(reply)
    with pytest.raises(ProviderError) as caught:
        complete(server, **options)
    assert "\n" not in caught.value.message and KEY not in caught.value.message
    return caught.value


def no_compat_thread_is_left() -> bool:
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if not any(t.name == "vanthor-compat-http" for t in threading.enumerate()):
            return True
        time.sleep(0.01)
    return False


# ================================================================ the request
def test_the_request_is_the_common_shape_and_carries_the_key_in_one_header(server):
    server.enqueue(wire.text_reply("hello"))
    response = complete(server)

    sent = server.last_request
    assert (sent.method, sent.path) == ("POST", "/v1/chat/completions")
    assert sent.headers["authorization"] == f"Bearer {KEY}"
    assert sent.headers["content-type"] == "application/json"
    assert KEY not in sent.body.decode() and KEY not in sent.path
    assert [v for k, v in sent.headers.items() if KEY in v and k != "authorization"] == []
    body = sent.json()
    assert body["model"] == "some/model-1" and body["n"] == 1 and body["stream"] is False
    assert body["max_tokens"] == 256 and "stream_options" not in body
    assert body["messages"] == [
        {"role": "system", "content": "Be brief."},
        {"role": "user", "content": "hi"},
    ]
    assert body["tools"] == [
        {
            "type": "function",
            "function": {
                "name": "calculator",
                "description": calculator_tool.spec().description,
                "parameters": calculator_tool.spec().input_schema,
            },
        }
    ]
    assert response == ModelResponse(
        message=Message.assistant(text="hello"),
        stop_reason=StopReason.END_TURN,
        usage=Usage(input_tokens=21, output_tokens=7),
        model="some/model-1",
    )


def test_tool_calls_and_results_go_out_as_the_wire_wants_them(server):
    call = ToolCall(id="call_1", name="calculator", arguments=CALC)
    request = REQUEST.model_copy(
        update={
            "messages": (
                Message.user("25 times 17"),
                Message.assistant(tool_calls=(call,)),
                Message.tool(
                    (ToolResult(tool_call_id="call_1", tool_name="calculator", content="425"),)
                ),
            )
        }
    )
    server.enqueue(wire.text_reply("425"))
    complete(server, request)

    messages = server.last_request.json()["messages"]
    assert messages[2] == {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                # A JSON string, not an object.
                "function": {"name": "calculator", "arguments": json.dumps(CALC)},
            }
        ],
    }
    assert messages[3] == {"role": "tool", "tool_call_id": "call_1", "content": "425"}


def test_an_endpoint_without_a_key_sends_no_authorization_header(server):
    server.enqueue(wire.text_reply("hello"))
    complete(server, api_key=None)
    assert "authorization" not in server.last_request.headers


def test_openrouters_address_is_one_endpoint_like_any_other(server):
    """The adapter is host-neutral. OpenRouter's OpenAI-compatible endpoint is
    ``https://openrouter.ai/api/v1/chat/completions`` with a Bearer key: a
    base URL with a path in front of ``/chat/completions``. Nothing is sent
    here: the address is only taken apart."""
    built = OpenAICompatProvider(
        name="openrouter", base_url="https://openrouter.ai/api/v1/", api_key=SecretStr(KEY)
    )
    assert built.name == "compat_openrouter"
    assert (built._host, built._port, built._path) == (
        "openrouter.ai",
        None,
        "/api/v1/chat/completions",
    )
    assert built._tls is not None and built._local is False
    # The same path shape against the fake server, with the Bearer header.
    server.enqueue(wire.text_reply("hello"))
    local = OpenAICompatProvider(
        name="openrouter", base_url=f"{server.url}/api/v1", api_key=SecretStr(KEY)
    )
    run(local.complete(REQUEST))
    assert server.last_request.path == "/api/v1/chat/completions"
    assert server.last_request.headers["authorization"] == f"Bearer {KEY}"
    # No header that names this project or its author is added.
    assert {"http-referer", "x-title", "x-openrouter-title"} & set(
        server.last_request.headers
    ) == set()
    # The example file names it, with no key.
    example = {endpoint.name: endpoint for endpoint in load_endpoints(EXAMPLES / "endpoints.json")}
    assert example["openrouter"].base_url == "https://openrouter.ai/api/v1"
    assert example["openrouter"].key_env == "VANTHOR_OPENROUTER_API_KEY"


# =========================================================== reading the answer
def test_a_tool_call_is_mapped_and_its_plain_id_kept(server):
    server.enqueue(wire.tool_call_reply(wire.tool_call("calculator", CALC, "call_abc123")))
    response = complete(server)
    assert response.stop_reason is StopReason.TOOL_USE
    assert response.message.tool_calls == (
        ToolCall(id="call_abc123", name="calculator", arguments=CALC),
    )
    assert response.message.text is None


@pytest.mark.parametrize(
    "wire_id", [None, "", "x" * 129, "has space", "new\nline", 7, "call_dup", "ü"]
)
def test_an_id_that_is_not_short_and_plain_is_replaced(server, wire_id):
    first = wire.tool_call("calculator", CALC, "call_dup")
    second = wire.tool_call("calculator", CALC, None)
    second["id"] = wire_id
    server.enqueue(wire.tool_call_reply(first, second))
    response = complete(server, id_factory=lambda: "call_generated")
    assert [call.id for call in response.message.tool_calls] == ["call_dup", "call_generated"]


def test_stop_with_tool_calls_is_a_tool_use(server):
    # Some hosts say "stop" for an answer that carries calls. The calls decide.
    message = {
        "role": "assistant",
        "content": None,
        "tool_calls": [wire.tool_call("calculator", CALC)],
    }
    server.enqueue(json_reply(wire.chat_body(message, "stop")))
    assert complete(server).stop_reason is StopReason.TOOL_USE


def test_length_is_the_token_limit(server):
    server.enqueue(wire.text_reply("cut off he", finish_reason="length"))
    assert complete(server).stop_reason is StopReason.MAX_TOKENS


def test_reasoning_beside_the_answer_is_dropped(server):
    for field in ("reasoning_content", "reasoning"):
        message = {"role": "assistant", "content": "425.", field: "Let me think. 25 x 17..."}
        server.enqueue(json_reply(wire.chat_body(message)))
        response = complete(server)
        assert response.message.text == "425."
        assert "think" not in response.model_dump_json()


def test_the_model_is_the_one_asked_for_never_the_hosts_claim(server):
    server.enqueue(wire.text_reply("hello", model="an-expensive-model"))
    assert complete(server).model == "some/model-1"


def test_an_answer_without_usage_has_no_counts_which_accounting_reads_as_unknown(server):
    body = wire.chat_body({"role": "assistant", "content": "hello"})
    del body["usage"]
    server.enqueue(json_reply(body))
    assert complete(server).usage == Usage()

    from vanthor.gateway.accounting import ModelPrice, PriceTable, UsageLedger

    ledger = UsageLedger()
    ledger.record(provider="compat_fake", model="some/model-1", usage=Usage())
    table = PriceTable(
        prices=(
            ModelPrice(
                provider="compat_fake",
                model="some/model-1",
                input_per_million="1",
                output_per_million="2",
            ),
        )
    )
    # Unknown, never zero (ADR-0012): a priced model whose call reported nothing.
    assert table.cost_of(ledger.by_model()).total is None


def test_reasoning_tokens_are_inside_the_completion_count_and_are_counted(server):
    usage = {
        "prompt_tokens": 100,
        "completion_tokens": 900,
        "completion_tokens_details": {"reasoning_tokens": 850},
        "prompt_tokens_details": {"cached_tokens": 60},
    }
    server.enqueue(wire.text_reply("hello", usage=usage))
    # Cached input is charged in full: the counts are taken as they are.
    assert complete(server).usage == Usage(input_tokens=100, output_tokens=900)


def test_an_impossible_token_count_is_refused(server):
    usage = {"prompt_tokens": 10**30, "completion_tokens": 1}
    assert "impossibly large" in refused(server, wire.text_reply("x", usage=usage)).message


# ------------------------------------------------------------ every refusal of 4.2
def test_no_choice_and_more_than_one_choice_are_refused(server):
    one = {"index": 0, "message": {"role": "assistant", "content": "a"}, "finish_reason": "stop"}
    for choices in ([], [one, one], None, "x", [7]):
        body = wire.chat_body({"role": "assistant", "content": "a"}, choices=choices)
        message = refused(server, json_reply(body)).message
        assert "choice" in message


@pytest.mark.parametrize(
    "arguments",
    ["[1, 2, 3]", '"text"', "7", "null", '{"a": 1', "{'a': 1}", '{"a": NaN}', "not json"],
)
def test_arguments_that_are_not_a_json_object_are_refused_never_repaired(server, arguments):
    reply = wire.tool_call_reply(wire.tool_call("calculator", arguments))
    assert "arguments" in refused(server, reply).message


def test_arguments_sent_as_an_object_instead_of_text_are_refused(server):
    call = wire.tool_call("calculator", CALC)
    call["function"]["arguments"] = CALC
    assert "not a JSON string" in refused(server, wire.tool_call_reply(call)).message


def test_a_tool_with_no_parameters_may_have_empty_arguments(server):
    for arguments in ("", "  ", "{}"):
        server.enqueue(wire.tool_call_reply(wire.tool_call("calculator", arguments)))
        assert complete(server).message.tool_calls[0].arguments == {}


def test_a_tool_call_with_no_name_or_no_function_is_refused(server):
    nameless = wire.tool_call("", CALC)
    assert "no function name" in refused(server, wire.tool_call_reply(nameless)).message
    assert "function call" in refused(server, wire.tool_call_reply({"id": "x"})).message
    other = wire.tool_call("calculator", CALC)
    other["type"] = "custom"
    assert "function call" in refused(server, wire.tool_call_reply(other)).message
    body = wire.chat_body({"role": "assistant", "content": None, "tool_calls": "x"}, "tool_calls")
    assert "not a list" in refused(server, json_reply(body)).message


def test_an_unknown_finish_reason_is_refused(server):
    for word in ("function_call", "weird\nword", None, 7):
        reply = wire.text_reply("hello", finish_reason=word)
        assert "finish_reason" in refused(server, reply).message
    # "tool_calls" with no call is a claim with nothing behind it.
    reply = wire.text_reply("hello", finish_reason="tool_calls")
    assert "sent no tool call" in refused(server, reply).message


def test_a_content_filter_is_a_provider_error_that_is_not_retried(server):
    error = failed(server, wire.text_reply("", finish_reason="content_filter"))
    assert error.retryable is False and "content filter" in error.message


def test_other_unusable_answers_are_refused(server):
    assert "valid JSON" in refused(server, Reply(body=b"<html>")).message
    assert "JSON object" in refused(server, json_reply([1])).message
    body = wire.chat_body({"role": "user", "content": "hi"})
    assert "assistant" in refused(server, json_reply(body)).message
    body = wire.chat_body({"role": "assistant", "content": [{"type": "text", "text": "a"}]})
    assert "not a string" in refused(server, json_reply(body)).message
    body = wire.chat_body("text")  # type: ignore[arg-type]
    assert "no message" in refused(server, json_reply(body)).message


def test_the_body_is_read_under_a_size_cap(server):
    big = wire.text_reply("x" * 5000)
    assert "limit" in refused(server, big, max_response_bytes=1000).message
    # Also when the host declares no length.
    reply = Reply(body=big.body, omit_length=True)
    assert "limit" in refused(server, reply, max_response_bytes=1000).message


# ================================================================== failures
@pytest.mark.parametrize(
    ("status", "retryable"),
    [
        (408, True),
        (425, True),
        (429, True),
        (500, True),
        (503, True),
        (529, True),
        (400, False),
        (401, False),
        (403, False),
        (404, False),
        (422, False),
        (302, False),
    ],
)
def test_failures_are_classified_by_status_and_never_retried_here(server, status, retryable):
    error = failed(server, wire.error_reply(status, "simulated"))
    assert error.retryable is retryable
    assert f"HTTP {status}" in error.message and "simulated" in error.message
    assert error.unmetered is False
    assert len(server.requests) == 1  # the adapter itself never asks twice


def test_a_redirect_is_never_followed(server):
    elsewhere = unused_local_url()
    reply = Reply(status=307, headers={"Location": f"{elsewhere}/v1/chat/completions"})
    error = failed(server, reply)
    assert error.retryable is False and "never followed" in error.message
    assert len(server.requests) == 1


def test_a_key_the_host_sends_back_is_scrubbed_before_the_text_is_quoted(server):
    for body in (
        {"error": {"message": f"Incorrect API key provided: {KEY}. Find yours at ..."}},
        {"error": f"bad key {KEY}"},
        {"message": f"no such key: {KEY}"},
    ):
        error = failed(server, json_reply(body, 401))
        assert KEY not in error.message and "[redacted]" in error.message
        assert "key_env" in error.message
        assert KEY not in repr(error) and KEY not in str(error.__cause__)
    built = provider_for(server)
    assert KEY not in repr(built) and KEY not in str(vars(built))


def test_an_error_inside_a_200_answer_is_a_provider_error(server):
    # An aggregator answers 200 and reports the failure of the host behind it.
    error = failed(server, json_reply({"error": {"code": 429, "message": f"slow down {KEY}"}}))
    assert error.retryable is True and "slow down" in error.message and error.unmetered is True
    error = failed(server, json_reply({"error": {"code": "bad_model", "message": "no such"}}))
    assert error.retryable is False


def test_an_empty_error_field_is_not_an_error(server):
    for nothing in (None, "", {}, False):
        server.enqueue(wire.text_reply("hello", error=nothing))
        assert complete(server).message.text == "hello"


def test_a_refused_connection_is_retryable_and_did_no_work():
    provider = OpenAICompatProvider(name="fake", base_url=f"{unused_local_url()}/v1")
    with pytest.raises(ProviderError) as caught:
        run(provider.complete(REQUEST))
    assert caught.value.retryable is True and caught.value.unmetered is False
    assert "connection refused" in caught.value.message


# ============================================================== one deadline
def test_a_body_that_drips_is_given_up_at_the_deadline_not_a_timeout_per_byte(server):
    # One byte every 50 ms: each read is well inside any socket timeout.
    reply = Reply(body=wire.text_reply("x" * 400).body, drip_seconds=0.05)
    started = time.monotonic()
    error = failed(server, reply, timeout_seconds=0.5)
    waited = time.monotonic() - started
    assert error.retryable is True and error.unmetered is True
    assert "within 0.5s" in error.message or "timed out after 0.5s" in error.message
    assert waited < 3, waited
    assert no_compat_thread_is_left()


def test_headers_that_drip_are_inside_the_same_deadline(server):
    reply = Reply(body=wire.text_reply("hello").body, header_drip_seconds=0.05)
    started = time.monotonic()
    error = failed(server, reply, timeout_seconds=0.5)
    assert error.retryable is True and error.unmetered is True
    assert time.monotonic() - started < 3
    assert no_compat_thread_is_left()


def test_a_host_that_never_answers_times_out_as_unmetered(server):
    error = failed(server, Reply(hang=True), timeout_seconds=0.3)
    assert error.retryable is True and error.unmetered is True


def test_a_cancelled_call_ends_its_worker_thread(server):
    import asyncio

    server.enqueue(Reply(hang=True))
    provider = provider_for(server, timeout_seconds=30)

    async def cancelled() -> None:
        task = asyncio.ensure_future(provider.complete(REQUEST))
        # Cancelled once the request is in the server's hands, so the
        # worker thread is known to be waiting for an answer. Read from the
        # server, not guessed from a pause (Phase 1, B12).
        async with asyncio.timeout(10):
            while not server.requests:
                await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(cancelled())
    assert no_compat_thread_is_left()


# ======================================================= the connect phase (#107)
class _BlackHole:
    """``socket.create_connection`` for a host that drops every packet: it
    waits as long as it was allowed to and then times out."""

    def __init__(self) -> None:
        self.timeouts: list[float] = []

    def __call__(self, address: Any, timeout: float, *args: Any, **kwargs: Any) -> Any:
        self.timeouts.append(timeout)
        time.sleep(timeout)
        raise TimeoutError("timed out")


def test_a_black_holed_connect_ends_at_the_connect_bound_not_the_provider_timeout(monkeypatch):
    hole = _BlackHole()
    monkeypatch.setattr("socket.create_connection", hole)
    provider = OpenAICompatProvider(
        name="fake",
        base_url="http://127.0.0.1:9/v1",
        timeout_seconds=60,
        connect_timeout_seconds=0.2,
    )
    started = time.monotonic()
    with pytest.raises(ProviderError) as caught:
        run(provider.complete(REQUEST))
    assert time.monotonic() - started < 5
    assert hole.timeouts == [0.2]
    # Nothing was sent, so nothing can have been billed: retryable, and metered as nothing.
    assert caught.value.retryable is True and caught.value.unmetered is False
    assert "connection attempt within 0.2s" in caught.value.message
    assert no_compat_thread_is_left()


def test_the_connect_bound_is_never_more_than_the_whole_timeout(monkeypatch):
    hole = _BlackHole()
    monkeypatch.setattr("socket.create_connection", hole)
    provider = OpenAICompatProvider(
        name="fake", base_url="http://127.0.0.1:9/v1", timeout_seconds=0.1
    )
    with pytest.raises(ProviderError):
        run(provider.complete(REQUEST))
    assert hole.timeouts == [0.1]


def test_the_ollama_adapter_has_the_same_connect_bound(monkeypatch):
    hole = _BlackHole()
    monkeypatch.setattr("socket.create_connection", hole)
    provider = OllamaProvider(
        base_url="http://127.0.0.1:9", timeout_seconds=60, connect_timeout_seconds=0.2
    )
    request = REQUEST.model_copy(update={"model": "llama3.2"})
    started = time.monotonic()
    with pytest.raises(ProviderError) as caught:
        run(provider.complete(request))
    assert time.monotonic() - started < 5 and hole.timeouts == [0.2]
    assert caught.value.retryable is True and caught.value.unmetered is False
    assert "connection attempt within 0.2s" in caught.value.message
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and any(
        t.name == "vanthor-ollama-http" for t in threading.enumerate()
    ):
        time.sleep(0.01)
    assert not any(t.name == "vanthor-ollama-http" for t in threading.enumerate())
    with pytest.raises(ConfigurationError):
        OllamaProvider(connect_timeout_seconds=0)


def test_after_connecting_ollama_reads_with_the_call_timeout_again(server):
    # A connect bound shorter than the model's thinking time must not cut the answer.
    from tests.contract import fake_ollama

    reply = fake_ollama.text_reply("hello")
    server.enqueue(Reply(body=reply.body, header_drip_seconds=0.004))
    provider = OllamaProvider(base_url=server.url, timeout_seconds=10, connect_timeout_seconds=0.05)
    response = run(provider.complete(REQUEST.model_copy(update={"model": "llama3.2"})))
    assert response.message.text == "hello"


def test_a_route_of_a_chain_connects_within_the_chains_bound(tmp_path):
    endpoints = (Endpoint(name="fast", base_url="http://127.0.0.1:9/v1"),)
    config = ProviderConfig(
        provider="route_chat",
        endpoints=endpoints,
        routes=(
            RouteConfig(provider="compat_fast", model="m"),
            RouteConfig(provider="ollama", model="llama3.2"),
        ),
        first_event_seconds=3,
        timeout_seconds=60,
    )
    chain = build_provider(config)
    assert isinstance(chain, RoutingProvider)
    assert [route.provider._connect_timeout for route in chain.routes] == [3.0, 3.0]  # type: ignore[attr-defined]
    # Called directly there is no bound of a chain, so the default applies.
    direct = build_provider(config.model_copy(update={"provider": "compat_fast", "model": "m"}))
    assert direct._connect_timeout == 10.0  # type: ignore[attr-defined]


# ============================================================== the peer check
def test_a_local_address_that_did_not_reach_this_machine_is_refused_before_sending(
    server, monkeypatch
):
    # A hosts file that points "localhost" elsewhere: the socket's peer is
    # not a loopback address. Nothing of the request may be written.
    monkeypatch.setattr(openai_compat, "_peer_address", lambda sock: "203.0.113.9")
    server.enqueue(wire.text_reply("hello"))
    error = failed(server, wire.text_reply("never read"))
    assert error.retryable is False and "did not reach this machine" in error.message
    time.sleep(0.1)
    assert server.requests == []


def test_what_counts_as_a_loopback_peer():
    for address in ("127.0.0.1", "127.8.9.1", "::1", "::1%lo"):
        assert openai_compat._is_loopback(address), address
    for address in ("203.0.113.9", "10.0.0.5", "0.0.0.0", "::ffff:203.0.113.9", "", "localhost"):  # noqa: S104
        assert not openai_compat._is_loopback(address), address


def test_the_peer_is_only_checked_for_an_address_written_as_this_machine():
    assert OpenAICompatProvider(name="a", base_url="http://localhost:1/v1")._local
    assert OpenAICompatProvider(name="a", base_url="http://[::1]:1/v1")._local
    assert not OpenAICompatProvider(name="a", base_url="https://127.0.0.2/v1")._local
    assert not OpenAICompatProvider(name="a", base_url="https://127.0.0.1.nip.io/v1")._local


# ========================================================== the endpoints file
def write(tmp_path: Path, data: Any) -> Path:
    path = tmp_path / "endpoints.json"
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return path


GOOD = {
    "endpoints": [
        {
            "name": "together",
            "base_url": "https://api.together.xyz/v1/",
            "key_env": "VANTHOR_TOGETHER_API_KEY",
        },
        {"name": "box", "base_url": "http://127.0.0.1:8080/v1", "stream": False},
    ]
}


def test_an_endpoints_file_names_endpoints_and_the_variables_of_their_keys(tmp_path):
    together, box = load_endpoints(write(tmp_path, GOOD))
    assert (together.provider, together.base_url) == (
        "compat_together",
        "https://api.together.xyz/v1",
    )
    assert together.key_env == "VANTHOR_TOGETHER_API_KEY" and together.stream is True
    assert (box.provider, box.key_env, box.stream, box.local) == ("compat_box", None, False, True)
    assert not together.local


def test_the_example_files_load_and_hold_no_key():
    endpoints = load_endpoints(EXAMPLES / "endpoints.json")
    assert {endpoint.name for endpoint in endpoints} >= {"openrouter", "box"}
    text = (EXAMPLES / "endpoints.json").read_text(encoding="utf-8")
    assert "sk-" not in text and "Bearer" not in text


@pytest.mark.parametrize(
    "word", ["api_key", "key", "token", "Authorization", "API_KEY", "secret", "headers"]
)
def test_an_endpoints_file_with_a_key_in_it_is_refused(tmp_path, word):
    data = {"endpoints": [{"name": "x", "base_url": "https://example.test/v1", word: KEY}]}
    with pytest.raises(ConfigurationError) as caught:
        load_endpoints(write(tmp_path, data))
    assert "never does" in caught.value.message and "revoke" in caught.value.message
    assert KEY not in caught.value.message and KEY not in repr(caught.value)
    assert KEY not in str(caught.value.__cause__)


def test_a_key_written_where_the_variables_name_belongs_is_refused_and_not_quoted(tmp_path):
    for value in (KEY, "OPENROUTER_API_KEY", "VANTHOR_X_TOKEN", "vanthor_x_api_key"):
        data = {
            "endpoints": [{"name": "x", "base_url": "https://example.test/v1", "key_env": value}]
        }
        with pytest.raises(ConfigurationError) as caught:
            load_endpoints(write(tmp_path, data))
        assert "NAME of an environment variable" in caught.value.message
        assert value not in caught.value.message


@pytest.mark.parametrize(
    "base_url",
    [
        "http://example.test/v1",  # a key in the clear to another machine
        "http://192.168.1.20:8080/v1",  # the home network is not this machine
        "http://0.0.0.0:8080/v1",
        f"https://user:{KEY}@example.test/v1",
        f"https://example.test/v1?api_key={KEY}",
        "ftp://example.test/v1",
        "file:///etc/passwd",
        "example.test/v1",
    ],
)
def test_an_address_that_could_leak_a_key_is_refused_and_not_quoted(tmp_path, base_url):
    data = {"endpoints": [{"name": "x", "base_url": base_url}]}
    with pytest.raises(ConfigurationError) as caught:
        load_endpoints(write(tmp_path, data))
    assert KEY not in caught.value.message


def test_other_mistakes_in_an_endpoints_file_are_refused(tmp_path):
    one = {"name": "x", "base_url": "https://example.test/v1"}
    for data in (
        {"endpoints": []},
        {"endpoints": [one, one]},
        {"endpoints": [{**one, "name": "Has-Capitals"}]},
        {"endpoints": [{**one, "name": "x" * 26}]},
        {"endpoints": [{**one, "model": "m"}]},
        {"endpoints": [one], "default": "x"},
        {"endpoints": [{**one, "stream": "no"}]},
        {},
        '{"endpoints": [], "endpoints": []}',
        "not json",
    ):
        with pytest.raises(ConfigurationError):
            load_endpoints(write(tmp_path, data))


def test_an_endpoints_name_fits_an_agents_stored_provider():
    longest = "compat_" + "x" * 25
    assert len(longest) == 32 and endpoint_of(longest) == "x" * 25
    assert is_provider_name("compat_together") and is_provider_name(longest)
    for wrong in (
        "compat_",
        "compat_X",
        "compat_" + "x" * 26,
        "compat_1x",
        "compatx",
        "compat_a-b",
    ):
        assert endpoint_of(wrong) is None and not is_provider_name(wrong), wrong


# ============================================================ settings, factory
def test_the_default_provider_is_still_the_mock_and_no_address_is_built_in(tmp_path):
    assert Settings().provider == "mock" and Settings().endpoints_file is None
    assert Settings().provider_config().endpoints == ()
    assert env_name("endpoints_file") == "VANTHOR_ENDPOINTS_FILE"
    # An endpoint exists only in the file.
    with pytest.raises(ConfigurationError) as caught:
        Settings.from_env({"VANTHOR_PROVIDER": "compat_together"})
    assert "needs VANTHOR_ENDPOINTS_FILE" in caught.value.message
    with pytest.raises(ConfigurationError):
        Settings.from_env({"VANTHOR_CHAT_PROVIDER": "compat_together"})
    with pytest.raises(ConfigurationError) as caught:
        build_provider(ProviderConfig(provider="compat_together", model="m"))
    assert "not an endpoint of the endpoints file" in caught.value.message
    source = Path(openai_compat.__file__).read_text(encoding="utf-8")
    assert "DEFAULT_BASE_URL" not in source and "api.openai.com" not in source


def test_a_name_that_is_not_in_the_file_fails_when_the_provider_is_built(tmp_path):
    path = write(tmp_path, GOOD)
    settings = Settings.from_env(
        {
            "VANTHOR_PROVIDER": "compat_togehter",
            "VANTHOR_ENDPOINTS_FILE": str(path),
            "VANTHOR_MODEL": "m",
        }
    )
    with pytest.raises(ConfigurationError) as caught:
        build_provider(settings.provider_config())
    assert "compat_box, compat_together" in caught.value.message


def test_the_mock_provider_never_opens_the_endpoints_file(tmp_path):
    settings = Settings.from_env({"VANTHOR_ENDPOINTS_FILE": str(tmp_path / "missing.json")})
    assert settings.provider_config().endpoints == ()


def test_an_endpoint_is_a_provider_with_or_without_stream(tmp_path):
    together, box = load_endpoints(write(tmp_path, GOOD))
    streaming = build_endpoint_provider(together, api_key=SecretStr(KEY))
    whole = build_endpoint_provider(box, api_key=None)
    assert isinstance(streaming, StreamingModelProvider) and streaming.name == "compat_together"
    # "stream": false: no stream() at all, so the runtime and the router use complete().
    assert not isinstance(whole, StreamingModelProvider) and not hasattr(whole, "stream")
    assert whole.name == "compat_box"
    # A key that happens to be around is not sent to an endpoint that names no variable.
    assert build_endpoint_provider(box, api_key=SecretStr(KEY))._api_key is None  # type: ignore[attr-defined]
    with pytest.raises(ConfigurationError) as caught:
        build_endpoint_provider(together, api_key=None)
    assert "VANTHOR_TOGETHER_API_KEY" in caught.value.message
    # A compat provider has no default model.
    with pytest.raises(ConfigurationError):
        build_provider(ProviderConfig(provider="compat_box", endpoints=(together, box)))


def test_a_key_that_a_header_cant_carry_is_refused_without_being_quoted():
    for bad in ("two words", "line\nbreak", "ünïcode-key-12345", "   "):
        with pytest.raises(ConfigurationError) as caught:
            OpenAICompatProvider(
                name="x", base_url="https://example.test/v1", api_key=SecretStr(bad)
            )
        assert bad not in caught.value.message


def test_the_output_cap_is_the_setting_adr_0023_names(server):
    assert env_name("max_output_tokens") == "VANTHOR_MAX_OUTPUT_TOKENS"
    assert Settings().max_output_tokens == 1024
    for bad in ("0", "131073"):
        with pytest.raises(ConfigurationError):
            Settings.from_env({"VANTHOR_MAX_OUTPUT_TOKENS": bad})
    settings = Settings.from_env({"VANTHOR_MAX_OUTPUT_TOKENS": "4096"})
    builder = ContextBuilder(max_output_tokens=settings.max_output_tokens)
    request = builder.build(model="m", messages=(Message.user("hi"),), tools=())
    server.enqueue(wire.text_reply("hello"))
    complete(server, request)
    assert server.last_request.json()["max_tokens"] == 4096


# ==================================================================== the keys
def settings_with(tmp_path: Path, provider: str = "compat_together", **env: str) -> Settings:
    path = write(tmp_path, GOOD)
    return Settings.from_env(
        {
            "VANTHOR_PROVIDER": provider,
            "VANTHOR_ENDPOINTS_FILE": str(path),
            "VANTHOR_MODEL": "m",
            **env,
        }
    )


def test_a_key_is_read_from_the_environment_for_every_command(tmp_path, monkeypatch):
    monkeypatch.setenv("VANTHOR_TOGETHER_API_KEY", KEY)
    for dot_env in (True, False):
        config = endpoints_cli.provider_config(settings_with(tmp_path), dot_env=dot_env)
        assert config.endpoint_keys["together"].get_secret_value() == KEY
        assert KEY not in repr(config) and KEY not in config.model_dump_json()
        assert endpoints_cli.key_values(config) == frozenset({KEY})
        assert build_provider(config).name == "compat_together"


def test_dot_env_is_read_only_where_a_person_typed_the_command(tmp_path, monkeypatch):
    monkeypatch.delenv("VANTHOR_TOGETHER_API_KEY", raising=False)
    (tmp_path / ".env").write_text(f"OTHER=1\nVANTHOR_TOGETHER_API_KEY={KEY}\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    settings = settings_with(tmp_path)
    typed = endpoints_cli.provider_config(settings, dot_env=True)
    assert typed.endpoint_keys["together"].get_secret_value() == KEY
    # Nothing was put into the environment.
    import os

    assert "VANTHOR_TOGETHER_API_KEY" not in os.environ
    # The worker: the environment only. The provider then says which variable to set.
    unattended = endpoints_cli.provider_config(settings, dot_env=False)
    assert unattended.endpoint_keys == {}
    with pytest.raises(ConfigurationError) as caught:
        build_provider(unattended)
    assert "VANTHOR_TOGETHER_API_KEY" in caught.value.message and KEY not in caught.value.message


def test_a_dot_env_that_cant_be_used_is_an_error_without_its_content(tmp_path, monkeypatch):
    monkeypatch.delenv("VANTHOR_TOGETHER_API_KEY", raising=False)
    (tmp_path / ".env").write_text(
        f'VANTHOR_TOGETHER_API_KEY="{KEY} with a space"\n', encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigurationError) as caught:
        endpoints_cli.provider_config(settings_with(tmp_path), dot_env=True)
    assert KEY not in caught.value.message and "VANTHOR_TOGETHER_API_KEY" in caught.value.message


def test_only_the_keys_the_selected_provider_can_reach_are_read(tmp_path, monkeypatch):
    monkeypatch.setenv("VANTHOR_TOGETHER_API_KEY", KEY)
    # The box endpoint is selected: the other endpoint's key is not read.
    config = endpoints_cli.provider_config(settings_with(tmp_path, "compat_box"), dot_env=False)
    assert config.endpoint_keys == {}
    # The mock: no endpoint at all.
    config = endpoints_cli.provider_config(settings_with(tmp_path, "mock"), dot_env=False)
    assert config.endpoints == () and config.endpoint_keys == {}
    # A chain reads the keys of the endpoints its routes name.
    routes = tmp_path / "routes.json"
    routes.write_text(
        json.dumps(
            {
                "chains": {
                    "chat": [
                        {"name": "fast", "provider": "compat_together", "model": "m1"},
                        {"name": "backup", "provider": "compat_box", "model": "m2"},
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    settings = settings_with(tmp_path, "route_chat", VANTHOR_ROUTES_FILE=str(routes))
    config = endpoints_cli.provider_config(settings, dot_env=False)
    assert set(config.endpoint_keys) == {"together"}
    chain = build_provider(config)
    assert isinstance(chain, RoutingProvider)
    assert [(route.name, route.provider.name, route.model) for route in chain.routes] == [
        ("fast", "compat_together", "m1"),
        ("backup", "compat_box", "m2"),
    ]


# ============================================== review fixes (ADR-0024, 17.1)
def test_a_tool_call_in_an_answer_cut_at_the_token_limit_is_refused(server):
    """Decision 46: ``length`` with a tool call is a call the model did not
    finish writing. Its arguments can still be valid JSON."""
    for arguments in ("{}", json.dumps(CALC), '{"operation": "multiply"}'):
        message = {
            "role": "assistant",
            "content": None,
            "tool_calls": [wire.tool_call("calculator", arguments)],
        }
        reply = json_reply(wire.chat_body(message, "length"))
        error = refused(server, reply)
        assert "output token limit" in error.message and "max_output_tokens" in error.message
    # Text alone that was cut is still the token-limit stop reason, which the
    # runtime ends as output_truncated.
    server.enqueue(wire.text_reply("cut off he", finish_reason="length"))
    assert complete(server).stop_reason is StopReason.MAX_TOKENS


def test_a_403_says_it_may_be_the_key_or_the_hosts_refusal(server):
    error = failed(server, wire.error_reply(403, "flagged"))
    assert error.retryable is False
    assert "check the key" in error.message and "moderation" in error.message
    error = failed(server, wire.error_reply(401, "no"))
    assert "check the key" in error.message and "moderation" not in error.message


def test_a_400_is_one_clear_error_that_is_not_retried(server):
    """Decision 51: what a host answers when a conversation lacks something
    it wants back (reasoning details on a tool turn) is a 400. It must read
    as "the request was refused as written", and never be asked twice."""
    error = failed(server, wire.error_reply(400, "reasoning_details must be passed back"))
    assert error.retryable is False and error.unmetered is False
    assert "HTTP 400" in error.message and "reasoning_details must be passed back" in error.message
    assert "not retried" in error.message
    assert len(server.requests) == 1
    # The same refusal inside a 200 body, as an aggregator passes it on.
    inside = json_reply({"error": {"message": "bad request upstream", "code": 400}})
    assert failed(server, inside).retryable is False


def test_an_endpoint_may_have_its_own_output_cap_and_deadline(tmp_path, server):
    """Decision 48: the two values a reasoning model needs more of are
    settable for the endpoint that serves it, and for no other."""
    data = {
        "endpoints": [
            {
                "name": "slow",
                "base_url": f"{server.url}/v1",
                "max_output_tokens": 8192,
                "timeout_seconds": 300,
            },
            {"name": "plain", "base_url": f"{server.url}/v1"},
        ]
    }
    slow, plain = load_endpoints(write(tmp_path, data))
    assert (slow.max_output_tokens, slow.timeout_seconds) == (8192, 300.0)
    assert (plain.max_output_tokens, plain.timeout_seconds) == (None, None)

    built = build_endpoint_provider(slow, api_key=None, timeout_seconds=60)
    assert isinstance(built, OpenAICompatProvider)
    assert built.max_output_tokens == 8192 and built._timeout == 300.0
    other = build_endpoint_provider(plain, api_key=None, timeout_seconds=60)
    assert isinstance(other, OpenAICompatProvider)
    assert other.max_output_tokens is None and other._timeout == 60.0

    # The endpoint's cap is what goes on the wire, whole and streamed. The
    # other endpoint still sends what the request carries.
    server.enqueue(wire.text_reply("a"), wire.text_stream("a"), wire.text_reply("a"))
    run(built.complete(REQUEST))
    assert server.last_request.json()["max_tokens"] == 8192
    assert isinstance(built, StreamingOpenAICompatProvider)

    async def drain() -> None:
        async for _ in built.stream(REQUEST):
            pass

    run(drain())
    assert server.last_request.json()["max_tokens"] == 8192
    run(other.complete(REQUEST))
    assert server.last_request.json()["max_tokens"] == REQUEST.max_output_tokens


def test_an_endpoints_cap_and_deadline_have_the_bounds_of_the_settings(tmp_path):
    fields = Settings.model_fields
    assert openai_compat.MAX_OUTPUT_TOKENS == 131_072
    assert openai_compat.MAX_TIMEOUT_SECONDS == 600
    for bad in ("0", str(openai_compat.MAX_OUTPUT_TOKENS + 1)):
        with pytest.raises(ConfigurationError):
            Settings.from_env({"VANTHOR_MAX_OUTPUT_TOKENS": bad})
    with pytest.raises(ConfigurationError):
        Settings.from_env({"VANTHOR_PROVIDER_TIMEOUT_SECONDS": "601"})
    assert "max_output_tokens" in fields and "provider_timeout_seconds" in fields
    one = {"name": "x", "base_url": "https://example.test/v1"}
    for extra in (
        {"max_output_tokens": 0},
        {"max_output_tokens": 131_073},
        {"max_output_tokens": "8192"},
        {"max_output_tokens": True},
        {"max_output_tokens": 8192.5},
        {"timeout_seconds": 0},
        {"timeout_seconds": -1},
        {"timeout_seconds": 601},
        {"timeout_seconds": "long"},
    ):
        with pytest.raises(ConfigurationError):
            load_endpoints(write(tmp_path, {"endpoints": [{**one, **extra}]}))
    with pytest.raises(ConfigurationError):
        OpenAICompatProvider(name="x", base_url="https://example.test/v1", max_output_tokens=0)


def test_the_worst_case_of_a_lost_call_uses_the_cap_that_was_sent():
    """The runtime bounds a call whose usage is unknown by the output cap.
    An endpoint that sends its own cap must be counted with that one."""
    from vanthor.gateway.mock import ScriptedMockProvider, final
    from vanthor.gateway.routing import Route, output_token_cap

    capped = OpenAICompatProvider(
        name="a", base_url="https://example.test/v1", max_output_tokens=8192
    )
    lower = OpenAICompatProvider(name="b", base_url="https://example.test/v1", max_output_tokens=64)
    plain = OpenAICompatProvider(name="c", base_url="https://example.test/v1")
    mock = ScriptedMockProvider([final("x")])
    assert output_token_cap(capped, 1024) == 8192
    assert output_token_cap(lower, 1024) == 64
    assert output_token_cap(plain, 1024) == 1024 and output_token_cap(mock, 1024) == 1024
    router = RoutingProvider(
        [
            Route(name="one", provider=lower, model="m"),
            Route(name="two", provider=capped, model="m"),
            Route(name="three", provider=mock, model="m"),
        ]
    )
    # Any route may have been asked: the largest of them and of the request.
    assert output_token_cap(router, 1024) == 8192
    assert output_token_cap(RoutingProvider([Route(name="o", provider=lower, model="m")]), 9) == 64
    assert (
        output_token_cap(RoutingProvider([Route(name="o", provider=lower, model="m")]), 1024)
        == 1024
    )


def test_the_examples_for_the_first_real_run_load_and_agree(tmp_path):
    endpoints = {each.name: each for each in load_endpoints(EXAMPLES / "endpoints.json")}
    openrouter = endpoints["openrouter"]
    assert openrouter.base_url == "https://openrouter.ai/api/v1"
    assert openrouter.key_env == "VANTHOR_OPENROUTER_API_KEY"
    assert (openrouter.max_output_tokens, openrouter.timeout_seconds) == (8192, 300.0)
    assert endpoints["box"].max_output_tokens is None

    from decimal import Decimal

    from vanthor.gateway.accounting import load_price_table
    from vanthor.gateway.factory import load_routes_file

    table = load_price_table(EXAMPLES / "price-table-openrouter.json")
    price = table.price_for("compat_openrouter", "amazon/ergo-1.0")
    assert table.currency == "USD" and price is not None
    assert (price.input_per_million, price.output_per_million) == (Decimal("1.00"), Decimal("3.00"))
    # Priced for that provider only: the same model name elsewhere is unknown.
    assert table.price_for("mock", "amazon/ergo-1.0") is None
    text = (EXAMPLES / "price-table-openrouter.json").read_text(encoding="utf-8")
    assert "sk-" not in text

    chains = load_routes_file(EXAMPLES / "routes-openrouter.json").chains
    (route,) = chains["work"]
    assert (route.name, route.provider, route.model) == (
        "ergo",
        "compat_openrouter",
        "amazon/ergo-1.0",
    )


@pytest.mark.parametrize(
    "base_url",
    [
        f"https://example.test:{KEY}/v1",  # a key where the port belongs
        f"https://[{KEY}]/v1",  # ... and inside the brackets of an IPv6 address
        f"https://[::1/{KEY}",
        f"https://example.test:99999999{KEY}/v1",
    ],
)
def test_an_address_the_parser_refuses_is_not_quoted_by_the_refusal(tmp_path, base_url):
    """urlsplit's own messages quote the part they could not read."""
    data = {"endpoints": [{"name": "x", "base_url": base_url}]}
    with pytest.raises(ConfigurationError) as caught:
        load_endpoints(write(tmp_path, data))
    assert "base URL" in caught.value.message
    assert KEY not in everything_in(caught.value)
    with pytest.raises(ConfigurationError) as built:
        OpenAICompatProvider(name="x", base_url=base_url)
    assert KEY not in everything_in(built.value)


def test_a_key_written_as_a_field_name_is_not_printed(tmp_path):
    """An unknown field is refused without its name: a key pasted where a
    field's name belongs would otherwise be the "place" of the problem."""
    one = {"name": "x", "base_url": "https://example.test/v1"}
    for data in (
        {"endpoints": [{**one, KEY: "x"}]},
        {"endpoints": [{**one, KEY: {"nested": True}}]},
        {"endpoints": [one], KEY: 1},
        '{"endpoints": [{"name": "x", "base_url": "https://example.test/v1", '
        f'"{KEY}": 1, "{KEY}": 2}}]}}',
        f'{{"endpoints": [], "{KEY}": 1, "{KEY}": 2}}',
        f'{{"endpoints": [{{"name": "x", "{KEY}" }}]}}',  # not JSON at all
    ):
        with pytest.raises(ConfigurationError) as caught:
            load_endpoints(write(tmp_path, data))
        assert KEY not in everything_in(caught.value), caught.value.message
    with pytest.raises(ConfigurationError) as caught:
        load_endpoints(write(tmp_path, {"endpoints": [{**one, "model": "m"}]}))
    # The message still says what is allowed, so the mistake can be fixed.
    assert "not one of" in caught.value.message and "max_output_tokens" in caught.value.message
    assert "model" not in caught.value.message.split("not one of")[0]


def test_an_unreadable_answer_keeps_its_text_nowhere_on_the_error(server):
    """A JSONDecodeError holds the whole text it could not read. Chained to
    the adapter's error it would carry a host's body, with whatever the host
    echoed in it, to wherever the error goes."""
    bodies = [
        Reply(status=200, body=f"not json {KEY}".encode(), content_type="application/json"),
        wire.tool_call_reply(wire.tool_call("calculator", f"{{broken {KEY}")),
        wire.tool_call_reply(wire.tool_call("calculator", f'["{KEY}"]')),
        json_reply(wire.chat_body({"role": "assistant", "content": {"oops": KEY}})),
        wire.tool_call_reply(wire.tool_call(f"bad name {KEY} " + "x" * 300, CALC)),
    ]
    for reply in bodies:
        error = refused(server, reply)
        assert KEY not in everything_in(error), error.message
        assert len(chain_of(error)) == 1  # nothing is chained at all
