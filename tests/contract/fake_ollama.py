"""Builders for Ollama ``/api/chat`` wire responses, for the fake server."""

from __future__ import annotations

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
