"""Writes down what a turn did, whoever asked for it.

Three things are watched, at the seams both adapters go through:

* ``AgentRuntime.run``: which run was started, and how it ended;
* ``EventBus.publish``: every event of it, in order;
* ``ToolRegistry.execute``: every tool that really ran. An event says a tool
  completed. This is the call itself, so "zero invocations" is counted
  and not concluded.

What the model was sent is written down by :class:`WatchedModel`.

**What is normalized.** Values that are made anew on every run, and nothing
else: generated IDs, the random token on a delimiter line, times, and the
test's own temporary directory (a generated name too). An ID becomes
``<exe 1>``: numbered in the order it appears, so a recording still shows
that two places name the same run. Every other value is compared as it is.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from vanthor.gateway.mock import ArithmeticMockProvider, ScriptedMockProvider
from vanthor.gateway.provider import ModelRequest, ModelResponse
from vanthor.gateway.streaming import StreamEvent
from vanthor.observability.events import Event, EventBus
from vanthor.runtime.agent import AgentRuntime
from vanthor.runtime.execution import Execution
from vanthor.security.policy import PolicyRequest
from vanthor.tools.builtin import builtin_registry
from vanthor.tools.registry import ToolRegistry

# What can happen while a model call is in flight.
CTRL_C = "ctrl-c"
STOP_FILE = "stop file"
# The longest line of a recording that a value is still kept together on.
LINE = 160


@dataclass
class Turn:
    outcome: dict[str, Any] = field(default_factory=dict)
    requests: list[dict[str, Any]] = field(default_factory=list)
    tools_run: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)

    def as_json(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "requests": self.requests,
            "tools_run": self.tools_run,
            "events": self.events,
        }


class Recorder:
    """Watches every run between :meth:`watch` and the end of the test."""

    def __init__(self) -> None:
        self.turns: list[Turn] = []

    @property
    def _turn(self) -> Turn:
        assert self.turns, "something happened outside a run"
        return self.turns[-1]

    def request(self, request: ModelRequest) -> None:
        self._turn.requests.append(request.model_dump(mode="json"))

    def watch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        run, publish, execute = AgentRuntime.run, EventBus.publish, ToolRegistry.execute

        async def watched_run(runtime: AgentRuntime, objective: str, **kwargs: Any) -> Execution:
            turn = Turn()
            self.turns.append(turn)
            execution = await run(runtime, objective, **kwargs)
            turn.outcome = {**outcome(execution), "calculator": _verdict(runtime, execution)}
            return execution

        def watched_publish(bus: EventBus, event: Event) -> None:
            self._turn.events.append(event.model_dump(mode="json", exclude={"timestamp"}))
            publish(bus, event)

        async def watched_execute(
            registry: ToolRegistry, tool: Any, arguments: Any, context: Any, **kwargs: Any
        ) -> Any:
            ran = {"tool": tool.name, "arguments": arguments.model_dump(mode="json")}
            self._turn.tools_run.append(ran)
            result = await execute(registry, tool, arguments, context, **kwargs)
            ran.update(ok=result.ok, content=result.content, error_code=result.error_code)
            return result

        monkeypatch.setattr(AgentRuntime, "run", watched_run)
        monkeypatch.setattr(EventBus, "publish", watched_publish)
        monkeypatch.setattr(ToolRegistry, "execute", watched_execute)


def _verdict(runtime: AgentRuntime, execution: Execution) -> str:
    """What the run's policy says of the calculator, asked directly.

    A tool that is taken away is taken away twice: it is not offered, and
    the policy denies it (ADR-0024, decision 96). A run only ever shows the
    first of the two, so losing the second would show nowhere else.
    """
    tool = builtin_registry().get("calculator")
    assert tool is not None
    decision = runtime._policy.evaluate(
        PolicyRequest(
            tool=tool,
            arguments=tool.args_model.model_validate({"operation": "add", "a": 1, "b": 1}),
            agent_id=execution.agent_id,
            user_id=execution.user_id,
            workspace_id=execution.workspace_id,
        )
    )
    return f"{decision.decision.value}: {decision.reason}"


def outcome(execution: Execution) -> dict[str, Any]:
    """How a run ended, and as whom it ran."""
    return {
        "execution_id": execution.id,
        "user_id": execution.user_id,
        "workspace_id": execution.workspace_id,
        "agent_id": execution.agent_id,
        "session_id": execution.session_id,
        "provider": execution.provider,
        "model": execution.model,
        "available_tools": sorted(execution.available_tools),
        "limits": execution.limits.model_dump(mode="json"),
        "state": execution.state.value,
        "result": execution.result,
        "error_code": execution.error_code,
        "error_message": execution.error_message,
        "cancelled_by": execution.cancel_source,
        "iterations": execution.iterations,
        "tool_calls": execution.tool_calls,
        "resumed_messages": execution.history_length,
        "session_saved": execution.session_saved,
        "messages_left_out": execution.context_dropped,
        "knowledge": [chunk.ref for chunk in execution.knowledge],
        "usage": execution.usage_summary(),
        "cost": execution.cost_summary(),
    }


class WatchedModel:
    """A mock model that writes down every request, and during which
    something can happen: ``during`` maps the number of a call (from 0) to
    what happens while it is in flight."""

    name = "mock"

    def __init__(
        self,
        inner: ArithmeticMockProvider | ScriptedMockProvider,
        recorder: Recorder,
        *,
        during: Mapping[int, str],
        happens: Mapping[str, Callable[[], None]],
    ) -> None:
        self._inner = inner
        self._recorder = recorder
        self._during = during
        self._happens = happens
        self._calls = 0

    async def _begin(self, request: ModelRequest) -> None:
        self._recorder.request(request)
        what, self._calls = self._during.get(self._calls), self._calls + 1
        if what is not None:
            self._happens[what]()
        if what == CTRL_C:
            await asyncio.sleep(30)  # abandoned by the interrupt
            raise AssertionError("the interrupt did not end the call")

    async def complete(self, request: ModelRequest) -> ModelResponse:
        await self._begin(request)
        return await self._inner.complete(request)

    async def stream(self, request: ModelRequest) -> AsyncIterator[StreamEvent]:
        await self._begin(request)
        async for event in self._inner.stream(request):
            yield event


# ------------------------------------------------------------------ normalizing
_GENERATED = re.compile(
    # An ID with its prefix, then a bare delimiter token of the same length.
    r"\b(?P<kind>exe|ses|fct|doc|tsk|wrk)_[0-9a-f]{12,16}\b"
    r"|(?<![0-9a-zA-Z_])(?P<token>[0-9a-f]{16})(?![0-9a-zA-Z_])"
    r"|(?P<time>\b\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)?)"
    r"|(?P<date>\b\d{4}-\d\d-\d\d\b)"
)


class Normalizer:
    """One per recording, so that a number means the same thing all over it."""

    def __init__(self, directory: Path) -> None:
        # The two ways a path is written: as it is, and inside JSON.
        plain = str(directory)
        self._directories = sorted({plain, json.dumps(plain)[1:-1]}, key=len, reverse=True)
        self._numbers: dict[str, str] = {}
        self._counts: dict[str, int] = {}

    def text(self, text: str) -> str:
        for directory in self._directories:
            for separator in ("\\\\", "\\", "/"):
                text = text.replace(directory + separator, "<directory>/")
        return _GENERATED.sub(self._replace, text)

    def _replace(self, match: re.Match[str]) -> str:
        if match["time"]:
            return "<time>"
        if match["date"]:
            return "<date>"
        found = match[0]
        if found not in self._numbers:
            kind = match["kind"] or "token"
            self._counts[kind] = self._counts.get(kind, 0) + 1
            self._numbers[found] = f"<{kind} {self._counts[kind]}>"
        return self._numbers[found]

    def value(self, value: Any) -> Any:
        """``value`` as it is written to a recording."""
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            return {self.text(str(key)): self.value(item) for key, item in value.items()}
        if isinstance(value, list | tuple):
            return [self.value(item) for item in value]
        return value


def written(value: Any, indent: str = "") -> str:
    """``value`` as JSON for a person who reads a change of it: what fits on
    a line is one line (an event, a message), and the rest is opened up."""
    whole = json.dumps(value, ensure_ascii=False)
    if not isinstance(value, dict | list) or len(indent) + len(whole) <= LINE:
        return whole
    deeper = indent + " "
    if isinstance(value, dict):
        opened = [f"{json.dumps(key)}: {written(item, deeper)}" for key, item in value.items()]
        return "{\n" + ",\n".join(deeper + line for line in opened) + f"\n{indent}}}"
    opened = [written(item, deeper) for item in value]
    return "[\n" + ",\n".join(deeper + line for line in opened) + f"\n{indent}]"


def differences(found: Any, recorded: Any, where: str = "") -> list[str]:
    """Every place where two recordings differ, one line each: the whole of
    two recordings side by side tells a reader nothing."""
    if isinstance(found, dict) and isinstance(recorded, dict):
        return [
            line
            for key in [*recorded, *(key for key in found if key not in recorded)]
            for line in differences(
                found.get(key, "(absent)"), recorded.get(key, "(absent)"), f"{where}.{key}"
            )
        ]
    if isinstance(found, list) and isinstance(recorded, list) and len(found) == len(recorded):
        return [
            line
            for index, (one, other) in enumerate(zip(found, recorded, strict=True))
            for line in differences(one, other, f"{where}[{index}]")
        ]
    # 1 and True, and 1 and 1.0, are equal in Python and not in JSON.
    if type(found) is type(recorded) and found == recorded:
        return []
    return [f"{where.lstrip('.')}: recorded {recorded!r}, found {found!r}"]
