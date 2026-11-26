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
    MODEL_DELTA = "model.delta"
    MODEL_RESPONDED = "model.responded"
    MODEL_RETRY = "model.retry"
    TOOL_REQUESTED = "tool.requested"
    TOOL_REJECTED = "tool.rejected"
    TOOL_VALIDATED = "tool.validated"
    POLICY_ALLOWED = "policy.allowed"
    POLICY_DENIED = "policy.denied"
    APPROVAL_REQUESTED = "approval.requested"
    APPROVAL_RESOLVED = "approval.resolved"
    AUDIT_FAILED = "audit.failed"
    TOOL_COMPLETED = "tool.completed"
    TOOL_FAILED = "tool.failed"
    CONTEXT_APPENDED = "context.appended"
    CONTEXT_TRIMMED = "context.trimmed"
    SESSION_LOADED = "session.loaded"
    SESSION_SAVED = "session.saved"
    KNOWLEDGE_RETRIEVED = "knowledge.retrieved"
    KNOWLEDGE_DEGRADED = "knowledge.degraded"
    # ADR-0021: what other agents answered for this run's task was put in
    # front of the model, as untrusted data.
    DELEGATED_RESULTS = "delegation.results"
    LIMIT_REACHED = "limit.reached"
    USAGE_REPORTED = "usage.reported"
    # Slice 2 of ADR-0018: the workspace budget and the secrets broker.
    BUDGET_RESERVED = "budget.reserved"
    BUDGET_SETTLED = "budget.settled"
    BUDGET_FAILED = "budget.failed"
    SECRETS_PROVIDED = "secrets.provided"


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
    """Human-readable, tagged progress lines, e.g. ``[TOOL] Result: 425``.

    With ``live_text=True`` it also writes streamed model text as it arrives
    (``model.delta`` events), on ``[STREAM]`` lines that grow piece by piece.
    Without it those events are ignored, so the output is the same whether or
    not the runtime streamed.
    """

    def __init__(self, stream: TextIO | None = None, *, live_text: bool = False) -> None:
        self._stream = stream
        self._live_text = live_text
        self._mid_line = False  # a [STREAM] line is open and has no newline yet

    def handle(self, event: Event) -> None:
        out = self._stream or sys.stderr
        if event.type is EventType.MODEL_DELTA:
            if self._live_text:
                self._write_delta(out, str(event.data.get("text", "")))
            return
        if self._mid_line:
            print(file=out)  # finish the streamed line before the next tagged one
            self._mid_line = False
        line = render(event)
        if line is not None:
            print(line, file=out)

    def _write_delta(self, out: TextIO, text: str) -> None:
        for number, part in enumerate(terminal_safe(text, keep="\n").split("\n")):
            if number:
                print(file=out)
                self._mid_line = False
            if part:
                if not self._mid_line:
                    out.write(f"{STREAM_TAG} ")
                    self._mid_line = True
                out.write(part)
        out.flush()  # a delta that waits in a buffer isn't live


STREAM_TAG = "[STREAM]"
# Printable, and blank on the screen: U+2800 BRAILLE PATTERN BLANK, U+3164
# HANGUL FILLER, U+115F and U+1160 (the Hangul choseong and jungseong
# fillers) and U+FFA0 HALFWIDTH HANGUL FILLER. ``str.isprintable`` is true
# for each, so :func:`terminal_safe` names them.
BLANK_CHARACTERS = frozenset("\u2800\u3164\u115f\u1160\uffa0")


def terminal_safe(text: str, *, keep: str = "") -> str:
    """Make untrusted text safe to write to a terminal.

    Model output, tool names, tool results and provider messages all end up
    on someone's screen. A terminal obeys what it is sent: an escape sequence
    can clear the screen, move the cursor over earlier lines, recolor or
    retitle the window. So every character that isn't printable is replaced
    with a space. That covers the C0 and C1 control characters (ESC, BEL, CR,
    backspace) and the invisible Unicode format characters that reorder text
    (the bidirectional overrides). ``keep`` lists the exceptions a caller
    wants, such as ``"\\n\\t"`` for text that is meant to span lines.

    A few characters are printable and draw nothing: the Braille blank and
    the Hangul fillers (:data:`BLANK_CHARACTERS`). A run of them pads a line
    exactly like a run of spaces does, and nothing that shortens runs of
    spaces would see it. So each becomes a plain space here, which is what
    it looks like.

    This is the one sanitizer for terminal output. Structured sinks (JSONL,
    ``--json``) don't need it: JSON escapes control characters itself, and
    they keep the original text.
    """
    return "".join(
        ch if ch in keep or (ch.isprintable() and ch not in BLANK_CHARACTERS) else " "
        for ch in text
    )


def render(event: Event) -> str | None:
    """One console line for ``event``, safe to print, or None for no line.

    Event data is full of text the model or a provider chose (tool names,
    arguments, results, error messages, model names). The finished line is
    sanitized as a whole instead of field by field, so a field added later
    can't be forgotten, and a newline in a value can't start a second line
    that looks like one of the harness's own.
    """
    line = _render(event)
    return None if line is None else terminal_safe(line)


def _render(event: Event) -> str | None:
    d = event.data
    match event.type:
        case EventType.EXECUTION_CREATED:
            return f"[VANTHOR] Execution {event.execution_id} created (session {d['session_id']})"
        case EventType.STATE_CHANGED:
            return f"[CORE] State: {d['from']} -> {d['to']}"
        case EventType.MODEL_INVOKED:
            return f"[MODEL] Invoking {d['provider']} provider (iteration {d['iteration']})"
        case EventType.MODEL_DELTA:
            # A piece of text is not a line. ConsoleSink writes these itself
            # when asked to show streamed text.
            return None
        case EventType.MODEL_RESPONDED:
            return (
                f"[MODEL] {d['provider']}/{d['model']} responded: {d['stop_reason']} "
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
        case EventType.AUDIT_FAILED:
            return f"[AUDIT] Could not record {d['record']}: {d['error']}"
        case EventType.TOOL_COMPLETED:
            return f"[TOOL] Execution completed. Result: {d['content']}"
        case EventType.TOOL_FAILED:
            return f"[TOOL] Execution failed ({d['code']}): {d['content']}"
        case EventType.CONTEXT_APPENDED:
            return f"[CONTEXT] {d['count']} tool result(s) appended"
        case EventType.CONTEXT_TRIMMED:
            return (
                f"[CONTEXT] History over budget: the oldest {d['dropped']} message(s) "
                f"are not sent ({d['sent']} sent)"
            )
        case EventType.SESSION_LOADED:
            if d["messages"]:
                return f"[SESSION] Resumed {d['session_id']} ({d['messages']} earlier message(s))"
            return f"[SESSION] New session {d['session_id']}"
        case EventType.SESSION_SAVED:
            return (
                f"[SESSION] Saved {d['messages']} message(s) to {d['session_id']} "
                f"({d['total_messages']} in total)"
            )
        case EventType.KNOWLEDGE_RETRIEVED:
            if not d["chunks"]:
                return f"[KNOWLEDGE] No stored knowledge matched ({d['mode']} search)"
            refs = ", ".join(f"{c['document_id']}#{c['chunk']}" for c in d["chunks"])
            left_out = len(d["chunks"]) - d["injected"]
            note = f", {left_out} left out by the budget" if left_out else ""
            return (
                f"[KNOWLEDGE] Retrieved {len(d['chunks'])} chunk(s) by {d['mode']} search, "
                f"{d['injected']} sent as untrusted reference data{note}: {refs}"
            )
        case EventType.KNOWLEDGE_DEGRADED:
            return f"[KNOWLEDGE] Semantic search unavailable, using lexical only: {d['reason']}"
        case EventType.DELEGATED_RESULTS:
            refs = ", ".join(f"{r['task']} ({r['agent']}, {r['status']})" for r in d["results"])
            return (
                f"[DELEGATION] {len(d['results'])} delegated result(s) sent as untrusted "
                f"data: {refs}"
            )
        case EventType.LIMIT_REACHED:
            return f"[LIMIT] {d['limit']} reached ({d['detail']})"
        case EventType.USAGE_REPORTED:
            return (
                f"[USAGE] {d['model_calls']} model call(s), {d['input_tokens']} in / "
                f"{d['output_tokens']} out tokens, cost {_render_cost(d['cost'])}"
            )
        case EventType.BUDGET_RESERVED:
            if d["cap"] is None:
                return "[BUDGET] This run's usage is recorded (the workspace has no budget)"
            return (
                f"[BUDGET] Reserved {d['cap']} {d['currency']} of the workspace's budget: "
                "this run may spend no more"
            )
        case EventType.BUDGET_SETTLED:
            note = (
                ""
                if d["cost_known"]
                else " (its cost is unknown, so the most it can have cost counts)"
            )
            return f"[BUDGET] Recorded: {d['charged']} {d['currency']} counted{note}"
        case EventType.BUDGET_FAILED:
            return (
                f"[BUDGET] Could not record this run's usage ({d['error']}): "
                "what it reserved keeps counting against the budget"
            )
        case EventType.SECRETS_PROVIDED:
            missing = f", not available: {', '.join(d['missing'])}" if d["missing"] else ""
            short = d.get("too_short") or []
            refused = (
                f", refused (a secret must have at least 8 characters): {', '.join(short)}"
                if short
                else ""
            )
            handed = ", ".join(d["names"]) or "none"
            return f"[SECRETS] {d['tool']} was handed: {handed}{missing}{refused}"
        case EventType.EXECUTION_COMPLETED:
            return f"[CORE] Execution completed in {d['iterations']} iteration(s)"
        case EventType.EXECUTION_FAILED:
            return f"[CORE] Execution ended: {d['state']} ({d['code']}: {d['message']})"
    return None  # pragma: no cover - exhaustive match


_UNKNOWN_COST_REASONS = {"no_price": "no price for", "usage_missing": "no token counts from"}


def _render_cost(cost: dict[str, Any]) -> str:
    """``0.0042 USD``, or ``unknown (...)`` with the reason. Never a guessed number."""
    if cost["total"] is not None:
        return f"{cost['total']} {cost['currency']}"
    reasons = "; ".join(
        f"{_UNKNOWN_COST_REASONS[entry['unknown_reason']]} {entry['provider']}/{entry['model']}"
        for entry in cost["by_model"]
        if entry["cost"] is None
    )
    return f"unknown ({reasons})" if reasons else "unknown"
