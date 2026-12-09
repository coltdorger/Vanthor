"""Builders for Bedrock Converse API wire responses, for the fake server."""

from __future__ import annotations

from typing import Any

from tests.contract.fake_http import Reply, json_reply

FAKE_API_KEY = "ABSKQmVkcm9ja0FQSUtleS1GQUtFLWRvLW5vdC11c2U="  # not a real key


def converse_body(content: list[dict[str, Any]], stop_reason: str = "end_turn") -> dict[str, Any]:
    return {
        "output": {"message": {"role": "assistant", "content": content}},
        "stopReason": stop_reason,
        "usage": {"inputTokens": 21, "outputTokens": 7, "totalTokens": 28},
        "metrics": {"latencyMs": 12},
    }


def text_reply(text: str, stop_reason: str = "end_turn") -> Reply:
    return json_reply(converse_body([{"text": text}], stop_reason))


def tool_use_block(name: str, arguments: Any, call_id: str) -> dict[str, Any]:
    return {"toolUse": {"toolUseId": call_id, "name": name, "input": arguments}}


def tool_call_reply(*blocks: dict[str, Any]) -> Reply:
    return json_reply(converse_body(list(blocks), "tool_use"))


def error_reply(status: int, error_type: str = "ThrottlingException") -> Reply:
    return Reply(
        status=status,
        body=b'{"message": "simulated failure"}',
        headers={"x-amzn-ErrorType": f"{error_type}:http://internal.amazon.com/coral/"},
    )
