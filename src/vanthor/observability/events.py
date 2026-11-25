"""Structured execution events (VAN-019).

Every meaningful thing the runtime does is emitted as an :class:`Event`. Events
are the single source for console output, JSON logs, tests and, later,
persistence and Mission Control. Rendering is a *sink* concern, and the
runtime never prints.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterable
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, TextIO

from pydantic import BaseModel, ConfigDict, Field


class EventType(StrEnum):
    EXECUTION_CREATED = "execution.created"
    STATE_CHANGED = "execution.state_changed"
    EXECUTION_COMPLETED = "execution.completed"
    EXECUTION_FAILED = "execution.failed"
    MODEL_INVOKED = "model.invoked"
    MODEL_RESPONDED = "model.responded"
    MODEL_RETRY = "model.retry"
    TOOL_REQUESTED = "tool.requested"
    TOOL_REJECTED = "tool.rejected"
    TOOL_VALIDATED = "tool.validated"
    POLICY_ALLOWED = "policy.allowed"
    POLICY_DENIED = "policy.denied"
    APPROVAL_REQUESTED = "approval.requested"
    APPROVAL_RESOLVED = "approval.resolved"
    TOOL_COMPLETED = "tool.completed"
    TOOL_FAILED = "tool.failed"
    CONTEXT_APPENDED = "context.appended"
    LIMIT_REACHED = "limit.reached"


class Event(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: EventType
    execution_id: str
    sequence: int = Field(ge=0)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))
    data: dict[str, Any] = Field(default_factory=dict)


class EventSink(Protocol):
    def handle(self, event: Event) -> None: ...


class EventBus:
    """Fan events out to sinks.

    A failing sink must never break an execution, so sink errors are swallowed
    and counted.
    """

    def __init__(self, sinks: Iterable[EventSink] = ()) -> None:
        self._sinks = list(sinks)
        self.sink_errors = 0

    def add(self, sink: EventSink) -> None:
        self._sinks.append(sink)

    def publish(self, event: Event) -> None:
        for sink in self._sinks:
            try:
                sink.handle(event)
            except Exception:
                self.sink_errors += 1


class MemorySink:
    """Keeps events in a list, for tests and for building execution reports."""

    def __init__(self) -> None:
        self.events: list[Event] = []

    def handle(self, event: Event) -> None:
        self.events.append(event)

    def types(self) -> list[EventType]:
        return [e.type for e in self.events]


class JsonlSink:
    """Appends one JSON object per event to a file (machine-readable audit log)."""

    def __init__(self, path: Path) -> None:
        self._path = path
        path.parent.mkdir(parents=True, exist_ok=True)

    def handle(self, event: Event) -> None:
        with self._path.open("a", encoding="utf-8") as fh:
            fh.write(event.model_dump_json() + "\n")


class ConsoleSink:
    """Human-readable, tagged progress lines, e.g. ``[TOOL] Result: 425``."""

    def __init__(self, stream: TextIO | None = None) -> None:
        self._stream = stream

    def handle(self, event: Event) -> None:
        line = render(event)
        if line is not None:
            print(line, file=self._stream or sys.stderr)


def render(event: Event) -> str | None:
    d = event.data
    match event.type:
        case EventType.EXECUTION_CREATED:
            return f"[VANTHOR] Execution {event.execution_id} created (session {d['session_id']})"
        case EventType.STATE_CHANGED:
            return f"[CORE] State: {d['from']} -> {d['to']}"
        case EventType.MODEL_INVOKED:
            return f"[MODEL] Invoking {d['provider']} provider (iteration {d['iteration']})"
        case EventType.MODEL_RESPONDED:
            return (
                f"[MODEL] Responded: {d['stop_reason']} "
                f"({d['input_tokens']} in / {d['output_tokens']} out tokens)"
            )
        case EventType.MODEL_RETRY:
            return f"[MODEL] Retrying after provider error: {d['error']}"
        case EventType.TOOL_REQUESTED:
            return f"[AGENT] Tool requested: {d['tool']} {json.dumps(d['arguments'])}"
        case EventType.TOOL_REJECTED:
            return f"[TOOL] Rejected ({d['code']}): {d['error']}"
        case EventType.TOOL_VALIDATED:
            return "[TOOL] Arguments validated"
        case EventType.POLICY_ALLOWED:
            return "[POLICY] Tool execution authorized"
        case EventType.POLICY_DENIED:
            return f"[POLICY] Denied: {d['reason']}"
        case EventType.APPROVAL_REQUESTED:
            return f"[POLICY] Approval requested for {d['tool']}"
        case EventType.APPROVAL_RESOLVED:
            return f"[POLICY] Approval {'granted' if d['approved'] else 'declined'}"
        case EventType.TOOL_COMPLETED:
            return f"[TOOL] Execution completed. Result: {d['content']}"
        case EventType.TOOL_FAILED:
            return f"[TOOL] Execution failed ({d['code']}): {d['content']}"
        case EventType.CONTEXT_APPENDED:
            return f"[CONTEXT] {d['count']} tool result(s) appended"
        case EventType.LIMIT_REACHED:
            return f"[LIMIT] {d['limit']} reached ({d['detail']})"
        case EventType.EXECUTION_COMPLETED:
            return f"[CORE] Execution completed in {d['iterations']} iteration(s)"
        case EventType.EXECUTION_FAILED:
            return f"[CORE] Execution ended: {d['state']} ({d['code']}: {d['message']})"
    return None  # pragma: no cover - exhaustive match
