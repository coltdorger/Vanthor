"""Tool registry and structured tool execution.

The registry is the *only* way the runtime learns about tools, so new tools
can be added without touching the agent loop. Execution is split into two
explicit steps that the runtime calls separately, so permission evaluation can
sit between them:

1. :meth:`ToolRegistry.validate`: name lookup and schema validation.
2. :meth:`ToolRegistry.execute`: run the handler with a timeout and normalize
   the output into a JSON string.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, cast

from pydantic import BaseModel, ValidationError

from vanthor.core.errors import ToolExecutionError, ToolRegistrationError
from vanthor.tools.base import Tool, ToolContext, ToolOutput

MAX_RESULT_CHARS = 16_000


@dataclass(frozen=True, slots=True)
class ValidationOutcome:
    ok: bool
    tool: Tool | None = None
    arguments: BaseModel | None = None
    error_code: str | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class ExecutionOutcome:
    ok: bool
    content: str
    error_code: str | None = None


class ToolRegistry:
    def __init__(self, tools: Iterable[Tool] = ()) -> None:
        self._tools: dict[str, Tool] = {}
        for tool in tools:
            self.register(tool)

    # ---------------------------------------------------------------- registry
    def register(self, tool: Tool) -> None:
        if tool.name in self._tools:
            raise ToolRegistrationError(f"tool {tool.name!r} is already registered")
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return sorted(self._tools)

    def __contains__(self, name: object) -> bool:
        return name in self._tools

    def __len__(self) -> int:
        return len(self._tools)

    # ---------------------------------------------------------------- execution
    def validate(
        self, name: str, arguments: dict[str, Any], available: frozenset[str]
    ) -> ValidationOutcome:
        """Resolve and validate a model's tool call. Never raises for bad input.

        ``available`` is the set of tools exposed to *this* execution. A tool
        that is registered but not exposed is reported as unknown, so a model
        cannot reach tools it was never shown.
        """
        tool = self._tools.get(name)
        if tool is None or name not in available:
            return ValidationOutcome(
                ok=False, error_code="unknown_tool", error=f"unknown tool: {name!r}"
            )
        try:
            parsed = tool.args_model.model_validate(arguments)
        except ValidationError as exc:
            problems = "; ".join(
                f"{'.'.join(str(p) for p in err['loc']) or '<root>'}: {err['msg']}"
                for err in exc.errors()
            )
            return ValidationOutcome(
                ok=False, tool=tool, error_code="invalid_arguments", error=problems
            )
        return ValidationOutcome(ok=True, tool=tool, arguments=parsed)

    async def execute(
        self,
        tool: Tool,
        arguments: BaseModel,
        context: ToolContext,
        *,
        timeout_seconds: float | None = None,
    ) -> ExecutionOutcome:
        """Execute an already validated and authorized tool call.

        Expected failures become error outcomes. Unexpected exceptions also
        become error outcomes, but with a generic message so internal details
        aren't leaked to the model.
        """
        limit = (
            tool.timeout_seconds
            if timeout_seconds is None
            else min(tool.timeout_seconds, timeout_seconds)
        )
        try:
            output = await asyncio.wait_for(self._invoke(tool, arguments, context), limit)
            # Normalizing is inside the try: an unserializable return value is
            # a tool bug and must not escape into the runtime.
            content = normalize_output(output)
        except TimeoutError:
            return ExecutionOutcome(
                ok=False,
                content=_error_json("tool_timeout", f"tool timed out after {limit:g}s"),
                error_code="tool_timeout",
            )
        except ToolExecutionError as exc:
            return ExecutionOutcome(
                ok=False, content=_error_json(exc.code, exc.message), error_code=exc.code
            )
        except Exception:
            return ExecutionOutcome(
                ok=False,
                content=_error_json("tool_crashed", "the tool failed unexpectedly"),
                error_code="tool_crashed",
            )
        return ExecutionOutcome(ok=True, content=content)

    @staticmethod
    async def _invoke(tool: Tool, arguments: BaseModel, context: ToolContext) -> ToolOutput:
        if inspect.iscoroutinefunction(tool.handler):
            result: ToolOutput = await tool.handler(arguments, context)
            return result
        # Sync handlers run in a worker thread so they can't block the event loop.
        # Note: Python can't kill a thread, so a timed-out sync handler keeps
        # running in the background. Long-running tools should be async.
        sync_handler = cast(Callable[[BaseModel, ToolContext], ToolOutput], tool.handler)
        return await asyncio.to_thread(sync_handler, arguments, context)


def normalize_output(output: ToolOutput) -> str:
    """Turn any supported handler return value into a bounded JSON string."""
    if isinstance(output, BaseModel):
        text = output.model_dump_json()
    elif isinstance(output, str):
        text = json.dumps({"result": output})
    elif isinstance(output, dict):
        text = json.dumps(output, default=str, sort_keys=True)
    else:
        text = json.dumps({"result": output})
    if len(text) > MAX_RESULT_CHARS:
        text = json.dumps({"truncated": True, "preview": text[: MAX_RESULT_CHARS - 100]})
    return text


def _error_json(code: str, message: str) -> str:
    return json.dumps({"error": {"code": code, "message": message}})
