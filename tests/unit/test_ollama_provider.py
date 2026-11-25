"""Ollama-specific behavior: the wire format and the defensive edges.

The behavior shared by every provider is in ``tests/contract/``. These tests
cover what only this adapter does, against the same fake server.
"""

import json
from collections.abc import Iterator

import pytest

from tests.conftest import run
from tests.contract import fake_ollama
from tests.contract.fake_http import Reply, ScriptedHttpServer, json_reply
from vanthor.core.errors import ConfigurationError, InvalidModelResponse, ProviderError
from vanthor.core.messages import Message, ToolCall, ToolResult
from vanthor.gateway.adapter_support import clip_detail, is_retryable_status, new_tool_call_id
from vanthor.gateway.ollama import OllamaProvider, normalize_base_url
from vanthor.gateway.provider import ModelRequest, ModelResponse, StopReason
from vanthor.tools.builtin.calculator import calculator_tool

CALC = {"operation": "multiply", "a": 25, "b": 17}


@pytest.fixture
def server() -> Iterator[ScriptedHttpServer]:
    with ScriptedHttpServer() as started:
        yield started


def ask(
    server: ScriptedHttpServer, *messages: Message, tools: bool = True, **options: object
) -> ModelResponse:
    provider = OllamaProvider(base_url=server.url, **{"timeout_seconds": 5, **options})
    request = ModelRequest(
        model="llama3.2",
        system="Be brief.",
        messages=messages or (Message.user("hi"),),
        tools=(calculator_tool.spec(),) if tools else (),
        max_output_tokens=256,
    )
    return run(provider.complete(request))


# ------------------------------------------------------------ request encoding
def test_request_wire_format(server):
    server.enqueue(fake_ollama.text_reply("hello"))
    ask(server)

    sent = server.last_request
    assert (sent.method, sent.path) == ("POST", "/api/chat")
    assert sent.headers["content-type"] == "application/json"
    body = sent.json()
    assert body["model"] == "llama3.2"
    assert body["stream"] is False
    assert body["options"] == {"num_predict": 256}
    assert body["messages"] == [
        {"role": "system", "content": "Be brief."},
        {"role": "user", "content": "hi"},
    ]
    assert body["tools"] == [
        {
            "type": "function",
            "function": {
                "name": "calculator",
                "description": calculator_tool.description,
                "parameters": calculator_tool.spec().input_schema,
            },
        }
    ]


def test_tools_key_is_omitted_when_no_tools_are_exposed(server):
    server.enqueue(fake_ollama.text_reply("hello"))
    ask(server, tools=False)
    assert "tools" not in server.last_request.json()


def test_tool_history_is_encoded_as_one_tool_message_per_result(server):
    server.enqueue(fake_ollama.text_reply("done"))
    calls = (
        ToolCall(id="a", name="calculator", arguments=CALC),
        ToolCall(id="b", name="calculator", arguments={"operation": "add", "a": 1, "b": 2}),
    )
    results = (
        ToolResult(tool_call_id="a", tool_name="calculator", content='{"result":425}'),
        ToolResult(
            tool_call_id="b", tool_name="calculator", content='{"error":"x"}', is_error=True
        ),
    )
    ask(server, Message.user("go"), Message.assistant(tool_calls=calls), Message.tool(results))

    messages = server.last_request.json()["messages"]
    assert messages[2] == {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": "a", "function": {"name": "calculator", "arguments": CALC}},
            {
                "id": "b",
                "function": {
                    "name": "calculator",
                    "arguments": {"operation": "add", "a": 1, "b": 2},
                },
            },
        ],
    }
    assert messages[3:] == [
        {
            "role": "tool",
            "content": '{"result":425}',
            "tool_name": "calculator",
            "tool_call_id": "a",
        },
        {
            "role": "tool",
            "content": '{"error":"x"}',
            "tool_name": "calculator",
            "tool_call_id": "b",
        },
    ]


# ----------------------------------------------------------- response decoding
def test_usage_is_mapped_and_the_model_is_the_one_requested(server):
    # The server's "model" field is not used: the name selects the price, and
    # a server must not be able to choose the price it is charged at.
    server.enqueue(fake_ollama.text_reply("hello", model="some-free-model"))
    response = ask(server)
    assert (response.usage.input_tokens, response.usage.output_tokens) == (21, 7)
    assert response.model == "llama3.2"


@pytest.mark.parametrize("bad", [None, -5, "12", True, 1.5])
def test_missing_or_nonsense_token_counts_become_zero(server, bad):
    server.enqueue(fake_ollama.text_reply("hello", prompt_eval_count=bad, eval_count=bad, model=""))
    response = ask(server)
    assert response.usage.total_tokens == 0
    assert response.model == "llama3.2"


def test_length_maps_to_max_tokens(server):
    server.enqueue(fake_ollama.text_reply("cut off mid", done_reason="length"))
    assert ask(server).stop_reason is StopReason.MAX_TOKENS


def test_missing_done_reason_is_treated_as_a_normal_stop(server):
    body = fake_ollama.chat_body({"role": "assistant", "content": "hi"})
    del body["done_reason"]
    server.enqueue(json_reply(body))
    assert ask(server).stop_reason is StopReason.END_TURN


def test_whitespace_only_content_is_no_text(server):
    server.enqueue(
        fake_ollama.tool_call_reply({"name": "calculator", "arguments": CALC}, content=" \n")
    )
    response = ask(server)
    assert response.message.text is None
    assert response.stop_reason is StopReason.TOOL_USE


def test_generated_ids_are_unique_for_parallel_calls(server):
    server.enqueue(
        fake_ollama.tool_call_reply(
            {"name": "calculator", "arguments": CALC}, {"name": "calculator", "arguments": CALC}
        )
    )
    first, second = ask(server).message.tool_calls
    assert first.id != second.id
    assert first.id.startswith("call_") and second.id.startswith("call_")


def test_a_provider_supplied_id_is_kept_but_never_trusted_blindly(server):
    def call(call_id: object) -> dict[str, object]:
        return {"id": call_id, "function": {"name": "calculator", "arguments": CALC}}

    wire_calls = [call("call_abc"), call("call_abc"), call(""), call(7), call("x" * 500)]
    message = {"role": "assistant", "content": "", "tool_calls": wire_calls}
    server.enqueue(json_reply(fake_ollama.chat_body(message)))
    counter = iter(range(100))

    ids = [c.id for c in ask(server, id_factory=lambda: f"gen_{next(counter)}").message.tool_calls]
    # Kept once; the duplicate, empty, non-string and oversized IDs are replaced.
    assert ids == ["call_abc", "gen_0", "gen_1", "gen_2", "gen_3"]


def test_string_encoded_arguments_are_parsed(server):
    server.enqueue(
        fake_ollama.tool_call_reply({"name": "calculator", "arguments": json.dumps(CALC)})
    )
    assert ask(server).message.tool_calls[0].arguments == CALC


def test_missing_arguments_mean_no_arguments(server):
    server.enqueue(fake_ollama.tool_call_reply({"name": "calculator"}))
    assert ask(server).message.tool_calls[0].arguments == {}


def _message_reply(message: object, **overrides: object) -> Reply:
    return json_reply(fake_ollama.chat_body(message, **overrides))


@pytest.mark.parametrize(
    "reply",
    [
        Reply(body=b"\xff\xfe not utf-8"),
        Reply(body=b""),
        Reply(body=b'{"a": NaN}'),
        Reply(body=b"[" * 100_000),
        json_reply(["a", "list"]),
        _message_reply({"role": "assistant", "content": "hi"}, done=False),
        _message_reply("just a string"),
        _message_reply({"role": "user", "content": "hi"}),
        _message_reply({"role": "assistant", "content": 42}),
        _message_reply({"role": "assistant", "content": "hi"}, done_reason="load"),
        _message_reply({"role": "assistant", "content": "hi"}, done_reason=3),
        _message_reply({"role": "assistant", "tool_calls": "calculator"}),
        _message_reply({"role": "assistant", "tool_calls": ["calculator"]}),
        _message_reply({"role": "assistant", "tool_calls": [{"function": {"arguments": {}}}]}),
        _message_reply({"role": "assistant", "tool_calls": [{"function": {"name": "n" * 500}}]}),
        _message_reply(
            {"role": "assistant", "tool_calls": [{"function": {"name": "c", "arguments": "{oops"}}]}
        ),
        _message_reply(
            {"role": "assistant", "tool_calls": [{"function": {"name": "c", "arguments": "[1]"}}]}
        ),
    ],
    ids=[
        "not-utf8",
        "empty-body",
        "nan-constant",
        "nesting-bomb",
        "top-level-list",
        "not-done",
        "message-not-object",
        "wrong-role",
        "content-not-string",
        "unknown-done-reason",
        "done-reason-not-string",
        "tool-calls-not-list",
        "tool-call-not-object",
        "tool-call-without-name",
        "tool-name-too-long",
        "arguments-bad-json-string",
        "arguments-string-not-object",
    ],
)
def test_unusable_responses_raise_invalid_model_response(server, reply):
    server.enqueue(reply)
    with pytest.raises(InvalidModelResponse):
        ask(server)


def test_error_in_a_200_body_is_a_provider_error(server):
    server.enqueue(json_reply({"error": "model runner crashed"}))
    with pytest.raises(ProviderError, match="model runner crashed") as caught:
        ask(server)
    assert caught.value.retryable is False


# ------------------------------------------------------------------ transport
@pytest.mark.parametrize(
    ("status", "retryable"),
    [
        (400, False),
        (401, False),
        (403, False),
        (404, False),
        (408, True),
        (429, True),
        (500, True),
        (502, True),
        (503, True),
    ],
)
def test_http_status_mapping(server, status, retryable):
    server.enqueue(fake_ollama.error_reply(status, "boom"))
    with pytest.raises(ProviderError, match=f"HTTP {status}: boom") as caught:
        ask(server)
    assert caught.value.retryable is retryable


def test_model_not_found_explains_what_to_do(server):
    server.enqueue(fake_ollama.error_reply(404, "model 'nope' not found"))
    with pytest.raises(ProviderError, match="ollama pull"):
        ask(server)


def test_error_detail_is_sanitized_and_bounded(server):
    server.enqueue(fake_ollama.error_reply(500, "line one\n[CORE] forged log line " + "x" * 5000))
    with pytest.raises(ProviderError) as caught:
        ask(server)
    assert "\n" not in caught.value.message
    assert len(caught.value.message) < 400


def test_non_json_error_body_still_maps_by_status(server):
    server.enqueue(Reply(status=502, body=b"<html>Bad Gateway</html>"))
    with pytest.raises(ProviderError, match=r"HTTP 502$") as caught:
        ask(server)
    assert caught.value.retryable is True


def test_redirects_are_not_followed(server):
    server.enqueue(
        Reply(status=302, headers={"Location": f"{server.url}/elsewhere"}),
        fake_ollama.text_reply("should never be fetched"),
    )
    with pytest.raises(ProviderError, match="HTTP 302") as caught:
        ask(server)
    assert caught.value.retryable is False
    assert [r.path for r in server.requests] == ["/api/chat"]


def test_response_larger_than_the_cap_is_rejected(server):
    server.enqueue(fake_ollama.text_reply("x" * 5000))
    with pytest.raises(InvalidModelResponse, match="exceeded the 1024-byte limit"):
        ask(server, max_response_bytes=1024)


def test_cap_applies_without_a_content_length(server):
    # With no declared length the adapter has to count what it actually reads.
    server.enqueue(Reply(body=fake_ollama.text_reply("x" * 5000).body, omit_length=True))
    with pytest.raises(InvalidModelResponse, match="exceeded the 1024-byte limit"):
        ask(server, max_response_bytes=1024)


def test_a_trickling_response_cannot_outlive_the_timeout(server):
    # Each byte arrives well inside the socket timeout, so only the overall
    # deadline can stop this.
    server.enqueue(Reply(body=fake_ollama.text_reply("slow").body, drip_seconds=0.05))
    with pytest.raises(ProviderError, match="did not finish responding") as caught:
        ask(server, timeout_seconds=0.4)
    assert caught.value.retryable is True


def test_a_truncated_body_is_a_retryable_transport_failure(server):
    reply = fake_ollama.text_reply("hello")
    server.enqueue(Reply(body=reply.body[:10], declared_length=500))
    with pytest.raises(ProviderError, match="closed the connection") as caught:
        ask(server)
    assert caught.value.retryable is True


def test_environment_proxies_are_ignored(server, monkeypatch):
    # Prompts go straight to the configured base URL. A proxy variable (here,
    # one pointing nowhere) must not reroute them.
    for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    server.enqueue(fake_ollama.text_reply("direct"))
    assert ask(server).message.text == "direct"


def test_adapter_bugs_do_not_leak_raw_exceptions(server):
    def broken_factory() -> str:
        raise RuntimeError("bug in the adapter")

    server.enqueue(fake_ollama.tool_call_reply({"name": "calculator", "arguments": CALC}))
    with pytest.raises(ProviderError, match="RuntimeError") as caught:
        ask(server, id_factory=broken_factory)
    assert caught.value.retryable is False


def test_base_url_path_prefix_is_preserved(server):
    server.enqueue(fake_ollama.text_reply("hello"))
    provider = OllamaProvider(base_url=f"{server.url}/ollama/")
    assert provider.base_url == f"{server.url}/ollama"
    run(provider.complete(ModelRequest(model="m", messages=(Message.user("hi"),))))
    assert server.last_request.path == "/ollama/api/chat"


# -------------------------------------------------------------- configuration
@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://127.0.0.1/x",
        "127.0.0.1:11434",
        "http://",
        "http://user:secret@127.0.0.1:11434",
        "http://127.0.0.1:11434/?q=1",
        "http://127.0.0.1:11434/#frag",
        "http://127.0.0.1:notaport",
        "",
    ],
)
def test_unsafe_or_malformed_base_urls_are_rejected(url):
    with pytest.raises(ValueError):
        normalize_base_url(url)
    with pytest.raises(ConfigurationError, match="invalid Ollama base URL"):
        OllamaProvider(base_url=url)


def test_base_url_is_normalized():
    assert (
        normalize_base_url(" https://models.example.test:8443/ ")
        == "https://models.example.test:8443"
    )


@pytest.mark.parametrize("options", [{"timeout_seconds": 0}, {"max_response_bytes": 0}])
def test_nonsense_limits_are_rejected(options):
    with pytest.raises(ConfigurationError):
        OllamaProvider(**options)


# ------------------------------------------------------------- shared helpers
def test_retryable_statuses():
    assert all(is_retryable_status(s) for s in (408, 425, 429, 500, 503, 599))
    assert not any(is_retryable_status(s) for s in (200, 302, 400, 401, 403, 404, 422, 600))


def test_generated_tool_call_ids_are_unique_and_valid():
    ids = {new_tool_call_id() for _ in range(1000)}
    assert len(ids) == 1000
    assert all(i.startswith("call_") and len(i) <= 128 for i in ids)


def test_clip_detail():
    assert clip_detail("a\r\n\tb\x00c") == "a b c"
    assert clip_detail("x" * 1000, 10) == "x" * 9 + "…"


def test_a_dropped_connection_is_retryable():
    # A listener that accepts and hangs up without answering: what a crashing
    # or restarting server looks like from the client side.
    import socket
    import threading

    listener = socket.create_server(("127.0.0.1", 0))

    def hang_up() -> None:
        connection, _ = listener.accept()
        connection.close()

    thread = threading.Thread(target=hang_up, daemon=True)
    thread.start()
    try:
        provider = OllamaProvider(
            base_url=f"http://127.0.0.1:{listener.getsockname()[1]}", timeout_seconds=5
        )
        with pytest.raises(ProviderError, match="connection to ollama") as caught:
            run(provider.complete(ModelRequest(model="m", messages=(Message.user("hi"),))))
        assert caught.value.retryable is True
    finally:
        thread.join(timeout=5)
        listener.close()
