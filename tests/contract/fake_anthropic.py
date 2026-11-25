"""Builders for Anthropic Messages API wire responses, for the fake server.

The shapes follow the public API reference: a ``message`` object for a normal
reply, an ``error`` envelope for a failed one, and a ``text/event-stream`` body
of named events for a streamed one. The real SDK parses all of them, so these
tests exercise the SDK's own request and response handling, not a stand-in.

The key and the model are obviously fake on purpose. Nothing here is sent
anywhere but 127.0.0.1.
"""

from __future__ import annotations

import json
from typing import Any

from tests.contract.fake_http import Reply

FAKE_API_KEY = "sk-ant-test-FAKE-KEY-do-not-use-0123456789"  # not a real key
MODEL = "test-model"
INPUT_TOKENS, OUTPUT_TOKENS = 21, 7
_SSE = "text/event-stream"

_ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    429: "rate_limit_error",
    500: "api_error",
    503: "api_error",
    529: "overloaded_error",
}


def message_body(content: list[dict[str, Any]], **overrides: Any) -> dict[str, Any]:
    stop_reason = "tool_use" if any(b.get("type") == "tool_use" for b in content) else "end_turn"
    body: dict[str, Any] = {
        "id": "msg_test_0001",
        "type": "message",
        "role": "assistant",
        "model": MODEL,
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": INPUT_TOKENS, "output_tokens": OUTPUT_TOKENS},
    }
    body.update(overrides)
    return body


def text_block(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def tool_use_block(name: str, arguments: Any, call_id: str = "toolu_test_0001") -> dict[str, Any]:
    return {"type": "tool_use", "id": call_id, "name": name, "input": arguments}


def reply(body: dict[str, Any], status: int = 200, **headers: str) -> Reply:
    return Reply(
        status=status,
        body=json.dumps(body).encode("utf-8"),
        headers={"request-id": "req_test_0001", **headers},
    )


def text_reply(text: str, **overrides: Any) -> Reply:
    return reply(message_body([text_block(text)], **overrides))


def tool_call_reply(*blocks: dict[str, Any], **overrides: Any) -> Reply:
    return reply(message_body(list(blocks), **overrides))


def error_reply(status: int, message: str = "simulated failure", **headers: str) -> Reply:
    error = {"type": _ERROR_TYPES.get(status, "api_error"), "message": message}
    return reply(
        {"type": "error", "error": error, "request_id": "req_test_0001"}, status, **headers
    )


# ------------------------------------------------------------------ streaming
def sse(event: str, data: dict[str, Any]) -> bytes:
    """One server-sent event, as the API frames it."""
    return f"event: {event}\ndata: {json.dumps({'type': event, **data})}\n\n".encode()


def message_start(**overrides: Any) -> bytes:
    message = message_body([], stop_reason=None)
    message["usage"] = {"input_tokens": INPUT_TOKENS, "output_tokens": 1}
    message.update(overrides)
    return sse("message_start", {"message": message})


def ping() -> bytes:
    return sse("ping", {})


def text_block_events(index: int, *pieces: str, stop: bool = True) -> list[bytes]:
    events = [sse("content_block_start", {"index": index, "content_block": text_block("")})]
    events += [
        sse("content_block_delta", {"index": index, "delta": {"type": "text_delta", "text": piece}})
        for piece in pieces
    ]
    if stop:
        events.append(sse("content_block_stop", {"index": index}))
    return events


def tool_block_events(
    index: int, name: str, *fragments: str, call_id: str = "toolu_test_0001", stop: bool = True
) -> list[bytes]:
    """A streamed tool call: an empty input first, then the arguments as JSON text."""
    start = {"index": index, "content_block": tool_use_block(name, {}, call_id)}
    events = [sse("content_block_start", start)]
    events += [
        sse(
            "content_block_delta",
            {"index": index, "delta": {"type": "input_json_delta", "partial_json": fragment}},
        )
        for fragment in fragments
    ]
    if stop:
        events.append(sse("content_block_stop", {"index": index}))
    return events


def message_end(stop_reason: str, **delta: Any) -> list[bytes]:
    return [
        sse(
            "message_delta",
            {
                "delta": {"stop_reason": stop_reason, "stop_sequence": None, **delta},
                "usage": {"output_tokens": OUTPUT_TOKENS},
            },
        ),
        sse("message_stop", {}),
    ]


def error_event(error_type: str, message: str = "simulated failure") -> bytes:
    return sse("error", {"error": {"type": error_type, "message": message}})


def sse_reply(*events: bytes, **reply_options: Any) -> Reply:
    """A streamed reply with one event per HTTP chunk."""
    headers = {"request-id": "req_test_0001"}
    return Reply(parts=tuple(events), content_type=_SSE, headers=headers, **reply_options)


def text_stream(*pieces: str) -> Reply:
    """The streamed form of ``text_reply("".join(pieces))``."""
    return sse_reply(
        message_start(), ping(), *text_block_events(0, *pieces), *message_end("end_turn")
    )


def tool_call_stream(name: str, *fragments: str, call_id: str = "toolu_test_0001") -> Reply:
    """The streamed form of ``tool_call_reply(tool_use_block(name, ...))``."""
    return sse_reply(
        message_start(),
        *tool_block_events(0, name, *fragments, call_id=call_id),
        *message_end("tool_use"),
    )
