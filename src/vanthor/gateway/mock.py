"""Deterministic mock providers.

They let the whole harness be tested end to end with no network, no API key
and no cost, and they produce identical output on every run.

* :class:`ArithmeticMockProvider` behaves like a tiny tool-using model: it
  recognizes simple arithmetic objectives, asks for the ``calculator`` tool,
  then phrases the tool result as an answer.
* :class:`ScriptedMockProvider` replays a fixed list of responses or errors,
  which is how tests and CLI scenarios exercise failure paths precisely.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence

from vanthor.core.errors import ProviderError
from vanthor.core.messages import Message, Role, ToolCall, ToolResult, Usage
from vanthor.gateway.provider import ModelRequest, ModelResponse, StopReason

_OPERATIONS: dict[str, str] = {
    "plus": "add",
    "added to": "add",
    "+": "add",
    "minus": "subtract",
    "-": "subtract",
    "multiplied by": "multiply",
    "times": "multiply",
    "x": "multiply",
    "*": "multiply",
    "divided by": "divide",
    "/": "divide",
    "to the power of": "power",
    "^": "power",
    "modulo": "modulo",
    "mod": "modulo",
}
_NUMBER = r"-?\d+(?:\.\d+)?"
_OP_PATTERN = "|".join(re.escape(k) for k in sorted(_OPERATIONS, key=len, reverse=True))
_ARITHMETIC = re.compile(rf"({_NUMBER})\s*({_OP_PATTERN})\s*({_NUMBER})", re.IGNORECASE)


def _estimate_tokens(request: ModelRequest) -> int:
    """A crude, deterministic token estimate (roughly 4 characters per token)."""
    chars = len(request.system or "")
    for message in request.messages:
        chars += len(message.text or "")
        chars += sum(len(json.dumps(c.arguments)) + len(c.name) for c in message.tool_calls)
        chars += sum(len(r.content) for r in message.tool_results)
    return max(1, chars // 4)


def _parse_number(raw: str) -> int | float:
    return float(raw) if "." in raw else int(raw)


class ArithmeticMockProvider:
    """A rule-based stand-in for a tool-using model."""

    def __init__(self, model: str = "mock-arithmetic-1") -> None:
        self._model = model
        self._call_counter = 0

    @property
    def name(self) -> str:
        return "mock"

    async def complete(self, request: ModelRequest) -> ModelResponse:
        usage_in = _estimate_tokens(request)
        last = request.messages[-1] if request.messages else None

        # Second turn: a tool result is in context, so phrase the answer.
        if last is not None and last.role is Role.TOOL:
            return self._answer_from_results(last.tool_results, usage_in)

        objective = next(
            (m.text for m in reversed(request.messages) if m.role is Role.USER and m.text), ""
        )
        match = _ARITHMETIC.search(objective)
        tool_available = any(t.name == "calculator" for t in request.tools)
        if match is None or not tool_available:
            text = (
                "I can only handle simple arithmetic in mock mode, for example "
                "'Calculate 25 multiplied by 17'."
            )
            return self._final(text, usage_in)

        a, op_word, b = match.groups()
        self._call_counter += 1
        call = ToolCall(
            id=f"mock_call_{self._call_counter}",
            name="calculator",
            arguments={
                "operation": _OPERATIONS[op_word.lower()],
                "a": _parse_number(a),
                "b": _parse_number(b),
            },
        )
        return ModelResponse(
            message=Message.assistant(tool_calls=(call,)),
            stop_reason=StopReason.TOOL_USE,
            usage=Usage(input_tokens=usage_in, output_tokens=12),
            model=self._model,
        )

    def _answer_from_results(self, results: Sequence[ToolResult], usage_in: int) -> ModelResponse:
        result = results[0]
        if result.is_error:
            text = f"I could not complete the calculation: {result.content}"
        else:
            try:
                value = json.loads(result.content).get("result")
            except (ValueError, AttributeError):
                value = result.content
            text = f"The result is {value}."
        return self._final(text, usage_in)

    def _final(self, text: str, usage_in: int) -> ModelResponse:
        return ModelResponse(
            message=Message.assistant(text=text),
            stop_reason=StopReason.END_TURN,
            usage=Usage(input_tokens=usage_in, output_tokens=max(1, len(text) // 4)),
            model=self._model,
        )


class ScriptedMockProvider:
    """Replays a fixed script of responses and/or exceptions, in order.

    With ``repeat_last=True`` the final step repeats forever, which is how
    tests simulate a model stuck in a tool-calling loop.
    """

    def __init__(
        self,
        steps: Sequence[ModelResponse | Exception],
        *,
        repeat_last: bool = False,
        model: str = "mock-scripted-1",
    ) -> None:
        if not steps:
            raise ValueError("a script needs at least one step")
        self._steps = list(steps)
        self._repeat_last = repeat_last
        self._model = model
        self.requests: list[ModelRequest] = []

    @property
    def name(self) -> str:
        return "mock"

    def append(self, step: ModelResponse | Exception) -> None:
        """Add a step to the end of the script, for tests that build it as they go."""
        self._steps.append(step)

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        index = len(self.requests) - 1
        if index >= len(self._steps):
            if not self._repeat_last:
                raise ProviderError("mock script exhausted", retryable=False)
            index = len(self._steps) - 1
        step = self._steps[index]
        if isinstance(step, Exception):
            raise step
        return step


def tool_use(*calls: ToolCall, text: str | None = None) -> ModelResponse:
    """Build a scripted response that requests tools."""
    return ModelResponse(
        message=Message.assistant(text=text, tool_calls=tuple(calls)),
        stop_reason=StopReason.TOOL_USE,
        usage=Usage(input_tokens=10, output_tokens=10),
        model="mock-scripted-1",
    )


def final(text: str) -> ModelResponse:
    """Build a scripted final answer."""
    return ModelResponse(
        message=Message.assistant(text=text),
        stop_reason=StopReason.END_TURN,
        usage=Usage(input_tokens=10, output_tokens=5),
        model="mock-scripted-1",
    )
