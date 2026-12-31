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
import threading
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
    # The result as bounded JSON text: what a caller may pass on as it is.
    content: str
    error_code: str | None = None
    # The whole result text, when ``content`` is a cut preview of it. It is
    # here for the one caller that must look at all of it before it is cut:
    # the runtime removes the secrets a run handed out from the complete
    # text and only then bounds it (:func:`bound_output`). Cutting first can
    # leave half a secret at the cut, where nothing recognises it any more.
    complete: str | None = None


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
            # Serializing is inside the try: an unserializable return value is
            # a tool bug and must not escape into the runtime.
            whole = serialize_output(output)
        except TimeoutError:
            # Not "nothing happened". A synchronous handler runs in a thread
            # that can't be ended and goes on behind this answer, and a
            # coroutine may have handed work to one. What such a tool had
            # begun it may finish, and the caller must not be told
            # otherwise (Phase 1, B11).
            return ExecutionOutcome(
                ok=False,
                content=_error_json(
                    "tool_timeout",
                    f"tool timed out after {limit:g}s. A change the tool had already begun "
                    "may still be completed: look at the result before asking for it again",
                ),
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
        content = bound_output(whole)
        return ExecutionOutcome(
            ok=True, content=content, complete=None if content is whole else whole
        )

    @staticmethod
    def bound(text: str) -> str:
        """A result text cut to the size a result may have (:func:`bound_output`)."""
        return bound_output(text)

    @staticmethod
    async def _invoke(tool: Tool, arguments: BaseModel, context: ToolContext) -> ToolOutput:
        if inspect.iscoroutinefunction(tool.handler):
            result: ToolOutput = await tool.handler(arguments, context)
            return result
        # Sync handlers run in a worker thread so they can't block the event loop.
        # Note: Python can't kill a thread, so a timed-out sync handler keeps
        # running in the background, and the event loop waits for it when it
        # closes. A tool that changes something should be a coroutine that
        # passes its cancellation on to its own blocking work: see
        # ``off_loop`` below, which Forge's ``repo_write`` is handed.
        sync_handler = cast(Callable[[BaseModel, ToolContext], ToolOutput], tool.handler)
        return await asyncio.to_thread(sync_handler, arguments, context)


def normalize_output(output: ToolOutput) -> str:
    """Turn any supported handler return value into a bounded JSON string."""
    return bound_output(serialize_output(output))


def serialize_output(output: ToolOutput) -> str:
    """Any supported handler return value as JSON text, however long."""
    if isinstance(output, BaseModel):
        return output.model_dump_json()
    if isinstance(output, dict):
        return json.dumps(output, default=str, sort_keys=True)
    return json.dumps({"result": output})


def bound_output(text: str) -> str:
    """``text`` itself if it is short enough, otherwise a cut preview of it.

    Anything that must be removed from a result is removed before this is
    called, not after: see :class:`ExecutionOutcome`.
    """
    if len(text) > MAX_RESULT_CHARS:
        return json.dumps({"truncated": True, "preview": text[: MAX_RESULT_CHARS - 100]})
    return text


def _error_json(code: str, message: str) -> str:
    return json.dumps({"error": {"code": code, "message": message}})


async def off_loop[T](work: Callable[[Callable[[], bool]], T]) -> T:
    """Run blocking ``work`` in a thread, and tell it when its caller left.

    For a coroutine tool that changes something (Phase 1, B11). ``work`` is
    called with one question, ``caller_left``. It answers ``True`` once the
    coroutine that awaits this was cancelled, which is what the tool's
    timeout and a stop of the run both do to a coroutine handler. The work
    asks it as the last thing before its change, and makes no change after
    a ``True``: the caller has been told the call is over.

    What this does not do is end the thread. Work that is past its question
    finishes, after this has raised, and the event loop waits for it when
    it closes.
    """
    left = threading.Event()
    try:
        return await asyncio.to_thread(work, left.is_set)
    except asyncio.CancelledError:
        left.set()
        raise
