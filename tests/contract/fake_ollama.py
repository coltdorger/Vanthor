"""Builders for Ollama ``/api/chat`` wire responses, for the fake server."""

from __future__ import annotations

import json
from typing import Any

from tests.contract.fake_http import Reply, json_reply


def chat_body(message: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": "contract-model",
        "created_at": "2026-11-25T00:00:00Z",
        "message": message,
        "done": True,
        "done_reason": "stop",
        "prompt_eval_count": 21,
        "eval_count": 7,
    }
    body.update(overrides)
    return body


def text_reply(text: str, **overrides: Any) -> Reply:
    return json_reply(chat_body({"role": "assistant", "content": text}, **overrides))


def tool_call_reply(*calls: dict[str, Any], content: str = "", **overrides: Any) -> Reply:
    """Each call is an Ollama ``function`` object: ``{"name": ..., "arguments": {...}}``."""
    message = {
        "role": "assistant",
        "content": content,
        "tool_calls": [{"function": call} for call in calls],
    }
    return json_reply(chat_body(message, **overrides))


def error_reply(status: int, message: str = "simulated failure") -> Reply:
    return json_reply({"error": message}, status=status)


# ------------------------------------------------------------------ streaming
def stream_line(message: dict[str, Any] | None = None, **overrides: Any) -> dict[str, Any]:
    """One non-final line of a streamed ``/api/chat`` reply."""
    line: dict[str, Any] = {
        "model": "contract-model",
        "created_at": "2026-11-25T00:00:00Z",
        "message": message if message is not None else {"role": "assistant", "content": ""},
        "done": False,
    }
    line.update(overrides)
    return line


def done_line(**overrides: Any) -> dict[str, Any]:
    """The final line: an empty message plus the stop reason and token counts."""
    return chat_body({"role": "assistant", "content": ""}, **overrides)


def ndjson_reply(*lines: dict[str, Any], **reply_options: Any) -> Reply:
    """A streamed reply with one JSON line per HTTP chunk, as Ollama sends it."""
    parts = tuple(json.dumps(line).encode("utf-8") + b"\n" for line in lines)
    return Reply(parts=parts, **reply_options)


def text_lines(*pieces: str) -> list[dict[str, Any]]:
    return [stream_line({"role": "assistant", "content": piece}) for piece in pieces]


def text_stream(*pieces: str, **overrides: Any) -> Reply:
    """The streamed form of ``text_reply("".join(pieces))``."""
    return ndjson_reply(*text_lines(*pieces), done_line(**overrides))


def tool_call_stream(*calls: dict[str, Any], **overrides: Any) -> Reply:
    """The streamed form of ``tool_call_reply(*calls)``: Ollama sends each
    tool call whole, in one line, before the final line."""
    message = {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"function": call} for call in calls],
    }
    return ndjson_reply(stream_line(message), done_line(**overrides))


# ------------------------------------------------------------------ embeddings
def embed_reply(*vectors: list[float], **overrides: Any) -> Reply:
    """An ``/api/embed`` reply: one vector per input text (ADR-0017)."""
    body: dict[str, Any] = {
        "model": "contract-embed",
        "embeddings": [list(vector) for vector in vectors],
        "total_duration": 1,
        "prompt_eval_count": 3,
    }
    body.update(overrides)
    return json_reply(body)
