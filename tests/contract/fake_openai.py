"""Builders for OpenAI-compatible ``/chat/completions`` wire answers, for the fake server.

Both forms: the whole JSON answer of ``"stream": false`` and the server-sent
events of ``"stream": true``. Nothing here is a real host's: it is the common
shape the adapter is written against (ADR-0024, sections 4.2 and 4.6).
"""

from __future__ import annotations

import json
from typing import Any

from tests.contract.fake_http import Reply, json_reply

# Shaped like a key and obviously not one. Tests assert it appears nowhere.
FAKE_API_KEY = "sk-compat-test-0123456789abcdef0123456789abcdef"
SSE = "text/event-stream"
USAGE = {"prompt_tokens": 21, "completion_tokens": 7, "total_tokens": 28}


# ------------------------------------------------------------------- whole
def tool_call(name: str, arguments: Any, call_id: str | None = "call_abc123") -> dict[str, Any]:
    """One wire tool call. ``arguments`` that are not text are encoded as JSON text."""
    call: dict[str, Any] = {
        "type": "function",
        "function": {
            "name": name,
            "arguments": arguments if isinstance(arguments, str) else json.dumps(arguments),
        },
    }
    if call_id is not None:
        call["id"] = call_id
    return call


def chat_body(
    message: dict[str, Any], finish_reason: str | None = "stop", **overrides: Any
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 1_800_000_000,
        "model": "contract-model",
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": dict(USAGE),
    }
    body.update(overrides)
    return body


def text_reply(text: str, **overrides: Any) -> Reply:
    return json_reply(chat_body({"role": "assistant", "content": text}, **overrides))


def tool_call_reply(*calls: dict[str, Any], content: str | None = None, **overrides: Any) -> Reply:
    message = {"role": "assistant", "content": content, "tool_calls": list(calls)}
    return json_reply(chat_body(message, "tool_calls", **overrides))


def error_reply(status: int, message: str = "simulated failure") -> Reply:
    return json_reply({"error": {"message": message, "type": "simulated", "code": None}}, status)


# ------------------------------------------------------------------ streamed
def chunk(
    delta: dict[str, Any] | None = None, finish_reason: str | None = None, **overrides: Any
) -> dict[str, Any]:
    """One event of a streamed answer."""
    body: dict[str, Any] = {
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "created": 1_800_000_000,
        "model": "contract-model",
        "choices": [
            {"index": 0, "delta": {} if delta is None else delta, "finish_reason": finish_reason}
        ],
    }
    body.update(overrides)
    return body


def usage_chunk(**counts: int) -> dict[str, Any]:
    """The last event before ``[DONE]`` with ``include_usage``: counts, no choices."""
    return chunk(choices=[], usage={**USAGE, **counts})


def piece(
    index: int | None,
    *,
    name: str | None = None,
    call_id: str | None = None,
    arguments: str | None = None,
) -> dict[str, Any]:
    """One piece of a streamed tool call, as ``delta.tool_calls`` carries it."""
    made: dict[str, Any] = {}
    if index is not None:
        made["index"] = index
    if call_id is not None:
        made["id"] = call_id
    function: dict[str, Any] = {}
    if name is not None:
        made["type"] = "function"
        function["name"] = name
    if arguments is not None:
        function["arguments"] = arguments
    if function:
        made["function"] = function
    return made


def calls_chunk(*pieces: dict[str, Any]) -> dict[str, Any]:
    return chunk({"tool_calls": list(pieces)})


DONE = "[DONE]"


def sse_line(event: dict[str, Any] | str) -> bytes:
    data = event if isinstance(event, str) else json.dumps(event, ensure_ascii=False)
    return f"data: {data}\n\n".encode()


def sse_reply(*events: dict[str, Any] | str | bytes, **reply_options: Any) -> Reply:
    """A streamed reply, one event per HTTP chunk. Bytes are sent as they are."""
    parts = tuple(e if isinstance(e, bytes) else sse_line(e) for e in events)
    return Reply(parts=parts, content_type=SSE, **reply_options)


def raw_sse_reply(*parts: bytes, **reply_options: Any) -> Reply:
    """A streamed reply cut into HTTP chunks exactly where the test says."""
    return Reply(parts=parts, content_type=SSE, **reply_options)


def text_events(*pieces: str) -> list[dict[str, Any]]:
    first = [chunk({"role": "assistant", "content": ""})]
    return first + [chunk({"content": text}) for text in pieces]


def text_stream(*pieces: str, usage: bool = True) -> Reply:
    """The streamed form of ``text_reply("".join(pieces))``."""
    tail: list[dict[str, Any] | str] = [chunk(finish_reason="stop")]
    if usage:
        tail.append(usage_chunk())
    return sse_reply(*text_events(*pieces), *tail, DONE)


def tool_call_events(
    name: str, *fragments: str, call_id: str | None = "call_abc123", index: int = 0
) -> list[dict[str, Any]]:
    """A call whose first piece names it and whose arguments follow in pieces."""
    events = [calls_chunk(piece(index, name=name, call_id=call_id, arguments=""))]
    events += [calls_chunk(piece(index, arguments=fragment)) for fragment in fragments]
    return events


def tool_call_stream(
    name: str, *fragments: str, call_id: str | None = "call_abc123", usage: bool = True
) -> Reply:
    tail: list[dict[str, Any] | str] = [chunk(finish_reason="tool_calls")]
    if usage:
        tail.append(usage_chunk())
    return sse_reply(
        chunk({"role": "assistant", "content": None}),
        *tool_call_events(name, *fragments, call_id=call_id),
        *tail,
        DONE,
    )


# ------------------------------------------------- what an error can show
def chain_of(error: BaseException) -> list[BaseException]:
    """``error`` and everything chained to it, by cause and by context."""
    found: list[BaseException] = []
    todo: list[BaseException | None] = [error]
    while todo:
        each = todo.pop()
        if each is None or any(each is seen for seen in found):
            continue
        found.append(each)
        todo += [each.__cause__, each.__context__]
    return found


def everything_in(error: BaseException) -> str:
    """Every text an exception and its chain can show: what a traceback
    prints, and what the exceptions hold (a JSONDecodeError's document, a
    UnicodeDecodeError's bytes, a ValidationError's inputs)."""
    shown: list[str] = []
    for each in chain_of(error):
        shown += [repr(each), str(each), repr(each.args), repr(getattr(each, "__dict__", {}))]
        shown += [repr(getattr(each, name, "")) for name in ("doc", "object", "message")]
    return "\n".join(shown)
