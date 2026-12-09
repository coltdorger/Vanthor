"""Streaming responses (ADR-0013).

A provider that can stream offers ``stream(request)`` next to ``complete()``.
It yields provider-independent :data:`StreamEvent` objects as the model
produces output, in this order::

    StreamStart
    ( TextDelta
    | ToolCallStart  ToolCallArgumentsDelta*  ToolCallEnd     (per call index)
    | StreamUsage
    )*
    StreamStop

:class:`StreamAccumulator` checks that order and folds the events into the
same :class:`~vanthor.gateway.provider.ModelResponse` that ``complete()``
returns. There is exactly one accumulator, and every consumer uses it, so "the
stream of a response" and "the response" cannot drift apart, and the runtime
keeps a single code path for everything that happens *after* a model answers
(validation, tool execution, budgets).

Three rules worth knowing before reading the code:

* **A partial tool call is never acted on.** Argument fragments are only
  joined and parsed when the call's ``ToolCallEnd`` arrives, and the response
  only exists once ``StreamStop`` has arrived. Until then nothing downstream
  can see a tool call at all.
* **A stream that breaks the grammar is an**
  :class:`~vanthor.core.errors.InvalidModelResponse`, the same error a
  malformed ``complete()`` body gets. A stream whose *transport* fails raises
  :class:`~vanthor.core.errors.ProviderError` from the provider, as usual.
* **Size is bounded.** The accumulator stops at a character, a tool-call and
  an event cap, so an endless stream cannot grow memory or run without limit.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from vanthor.core.errors import InvalidModelResponse
from vanthor.core.messages import MAX_TOKEN_COUNT, Message, ToolCall, Usage
from vanthor.gateway.adapter_support import strict_json_loads
from vanthor.gateway.provider import (
    MAX_ROUTE_LABEL_CHARS,
    ModelProvider,
    ModelRequest,
    ModelResponse,
    StopReason,
)

# Text plus tool-call argument characters one response may accumulate. The
# same order of magnitude as the Ollama adapter's 4 MiB body cap.
DEFAULT_MAX_STREAM_CHARS = 4 * 1024 * 1024
DEFAULT_MAX_STREAM_TOOL_CALLS = 128
# Events one response may consist of. The character cap does not bound this:
# an event can carry no characters at all, so a stream of empty events would
# otherwise never reach any limit. A real answer is one event per token or
# so, which is orders of magnitude below this.
DEFAULT_MAX_STREAM_EVENTS = 1_000_000


class _Event(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class StreamStart(_Event):
    """Always the first event. Says who is answering, when the provider knows.

    ``model`` falls back to the requested model and ``provider`` to the
    provider that was called, exactly like the fields on ``ModelResponse``.
    ``route`` is the route of a named chain that answers (``chat/fast``), set
    by that chain's router and by nothing else (ADR-0024, section 13.4).
    """

    model: str | None = None
    provider: str | None = None
    route: str | None = Field(default=None, max_length=MAX_ROUTE_LABEL_CHARS)


class TextDelta(_Event):
    """The next piece of the assistant's text. Pieces are joined in order."""

    text: str


class ToolCallStart(_Event):
    """A tool call begins. ``index`` identifies it in the events that follow.

    The ID is final here: an adapter whose provider has none generates it
    before emitting this event (ADR-0011).
    """

    index: int = Field(ge=0)
    id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=128)


class ToolCallArgumentsDelta(_Event):
    """The next piece of a tool call's arguments, as JSON *text*.

    A fragment is not valid JSON on its own (``{"a": 2``), so it is never
    parsed alone.
    """

    index: int = Field(ge=0)
    fragment: str


class ToolCallEnd(_Event):
    """The call's arguments are complete and may now be parsed."""

    index: int = Field(ge=0)


class StreamUsage(_Event):
    """Token counts so far. Cumulative, not incremental: the latest value of
    each field replaces the previous one. ``None`` means "no news"."""

    input_tokens: int | None = Field(default=None, ge=0, le=MAX_TOKEN_COUNT)
    output_tokens: int | None = Field(default=None, ge=0, le=MAX_TOKEN_COUNT)


class StreamStop(_Event):
    """Always the last event. Without it the response is not complete."""

    stop_reason: StopReason


StreamEvent = (
    StreamStart
    | TextDelta
    | ToolCallStart
    | ToolCallArgumentsDelta
    | ToolCallEnd
    | StreamUsage
    | StreamStop
)


@runtime_checkable
class StreamingModelProvider(ModelProvider, Protocol):
    """A provider that can also deliver its answer incrementally.

    Streaming is an optional capability: ``ModelProvider`` is unchanged, and a
    provider without ``stream`` is still a complete provider.
    """

    def stream(self, request: ModelRequest) -> AsyncIterator[StreamEvent]:
        """Yield the events of one response.

        Failures follow the ``complete()`` contract and surface while
        iterating: :class:`~vanthor.core.errors.ProviderError` when the call
        or the connection fails (also mid-stream), and
        :class:`~vanthor.core.errors.InvalidModelResponse` when what arrived
        cannot be mapped. Implementations release their resources when the
        iterator is closed early.
        """
        ...


class _PendingCall:
    __slots__ = ("ended", "fragments", "id", "name")

    def __init__(self, call_id: str, name: str) -> None:
        self.id, self.name = call_id, name
        self.fragments: list[str] = []
        self.ended = False


class StreamAccumulator:
    """Folds stream events into a :class:`ModelResponse`.

    Feed every event to :meth:`add`, then call :meth:`result`. Both raise
    :class:`InvalidModelResponse` when the stream is not a well-formed
    response. The read-only properties say how far the stream got, which is
    what the runtime needs when a stream is cut short.
    """

    def __init__(
        self,
        request_model: str,
        *,
        max_chars: int = DEFAULT_MAX_STREAM_CHARS,
        max_tool_calls: int = DEFAULT_MAX_STREAM_TOOL_CALLS,
        max_events: int = DEFAULT_MAX_STREAM_EVENTS,
    ) -> None:
        self._request_model = request_model
        self._max_chars = max_chars
        self._max_tool_calls = max_tool_calls
        self._max_events = max_events
        self._events = 0
        self._started = False
        self._stop_reason: StopReason | None = None
        self._model: str | None = None
        self._provider: str | None = None
        self._route: str | None = None
        self._text: list[str] = []
        self._chars = 0
        # Insertion order is the order the calls were started, which is the
        # order they get in the message.
        self._calls: dict[int, _PendingCall] = {}
        self._arguments: dict[int, dict[str, object]] = {}
        self._ids: set[str] = set()
        self._input_tokens = 0
        self._output_tokens = 0

    # ------------------------------------------------------------ progress
    @property
    def started(self) -> bool:
        return self._started

    @property
    def stopped(self) -> bool:
        return self._stop_reason is not None

    @property
    def has_output(self) -> bool:
        """Whether any text or tool-call event has arrived."""
        return bool(self._text or self._calls)

    @property
    def usage(self) -> Usage:
        """The token counts reported so far (zeros until the provider says)."""
        return Usage(input_tokens=self._input_tokens, output_tokens=self._output_tokens)

    @property
    def model(self) -> str:
        return self._model or self._request_model

    @property
    def provider(self) -> str | None:
        return self._provider

    @property
    def route(self) -> str | None:
        """The route of a named chain that is answering, if a chain said so."""
        return self._route

    # ---------------------------------------------------------------- input
    def add(self, event: StreamEvent) -> None:
        if self.stopped:
            raise InvalidModelResponse("stream continued after its stop event")
        self._events += 1
        if self._events > self._max_events:
            raise InvalidModelResponse(
                f"streamed response exceeded the limit of {self._max_events} events"
            )
        if isinstance(event, StreamStart):
            if self._started:
                raise InvalidModelResponse("stream started twice")
            self._started = True
            self._model, self._provider = event.model or None, event.provider or None
            self._route = event.route or None
            return
        if not self._started:
            raise InvalidModelResponse("stream did not begin with a start event")

        if isinstance(event, TextDelta):
            if event.text:  # an empty piece adds nothing and is not kept
                self._grow(len(event.text))
                self._text.append(event.text)
        elif isinstance(event, ToolCallStart):
            self._start_call(event)
        elif isinstance(event, ToolCallArgumentsDelta):
            call = self._open_call(event.index)
            if event.fragment:
                self._grow(len(event.fragment))
                call.fragments.append(event.fragment)
        elif isinstance(event, ToolCallEnd):
            call = self._open_call(event.index)
            call.ended = True
            # The first moment the arguments are complete, and the only place
            # they are parsed.
            self._arguments[event.index] = _parse_arguments("".join(call.fragments))
            call.fragments.clear()
        elif isinstance(event, StreamUsage):
            if event.input_tokens is not None:
                self._input_tokens = event.input_tokens
            if event.output_tokens is not None:
                self._output_tokens = event.output_tokens
        elif isinstance(event, StreamStop):
            unfinished = [index for index, call in self._calls.items() if not call.ended]
            if unfinished:
                raise InvalidModelResponse("stream stopped in the middle of a tool call")
            self._stop_reason = event.stop_reason
        else:
            raise InvalidModelResponse("stream yielded something that is not a stream event")

    def _grow(self, chars: int) -> None:
        self._chars += chars
        if self._chars > self._max_chars:
            raise InvalidModelResponse(
                f"streamed response exceeded the {self._max_chars}-character limit"
            )

    def _start_call(self, event: ToolCallStart) -> None:
        if event.index in self._calls:
            raise InvalidModelResponse("stream started the same tool call twice")
        if event.id in self._ids:
            raise InvalidModelResponse("stream reused a tool-call ID")
        if len(self._calls) >= self._max_tool_calls:
            raise InvalidModelResponse(
                f"streamed response exceeded the limit of {self._max_tool_calls} tool calls"
            )
        self._ids.add(event.id)
        self._calls[event.index] = _PendingCall(event.id, event.name)

    def _open_call(self, index: int) -> _PendingCall:
        call = self._calls.get(index)
        if call is None:
            raise InvalidModelResponse("stream referred to a tool call it never started")
        if call.ended:
            raise InvalidModelResponse("stream continued a tool call after ending it")
        return call

    # --------------------------------------------------------------- output
    def result(self) -> ModelResponse:
        """The complete response. Raises if the stream never reached its stop event."""
        if self._stop_reason is None:
            raise InvalidModelResponse("stream ended without a stop event")
        text = "".join(self._text)
        try:
            calls = tuple(
                ToolCall(id=call.id, name=call.name, arguments=self._arguments[index])
                for index, call in self._calls.items()
            )
            return ModelResponse(
                # Whitespace-only text is no text, as in the adapters' complete().
                message=Message.assistant(text=text if text.strip() else None, tool_calls=calls),
                stop_reason=self._stop_reason,
                usage=self.usage,
                model=self.model,
                provider=self._provider,
                route=self._route,
            )
        except ValidationError as exc:
            # Events validate themselves, so this takes a provider that built
            # one without validation. It is still the provider's answer that
            # is unusable, not a crash.
            raise InvalidModelResponse(
                "streamed response did not fit the provider-independent response shape"
            ) from exc


def _parse_arguments(raw: str) -> dict[str, object]:
    if not raw.strip():
        return {}  # a tool with no parameters
    try:
        arguments = strict_json_loads(raw)
    except ValueError as exc:
        raise InvalidModelResponse("streamed tool call arguments were not valid JSON") from exc
    if not isinstance(arguments, dict):
        raise InvalidModelResponse("streamed tool call arguments were not a JSON object")
    return arguments


async def collect_stream(events: AsyncIterator[StreamEvent], request_model: str) -> ModelResponse:
    """Drain ``events`` into the response they describe."""
    accumulator = StreamAccumulator(request_model)
    async for event in events:
        accumulator.add(event)
    return accumulator.result()


def _pieces(text: str, size: int | None) -> Iterator[str]:
    if size is None:
        yield text
        return
    for start in range(0, len(text), size):
        yield text[start : start + size]


def replay_as_stream(
    response: ModelResponse, *, chunk_chars: int | None = None
) -> Iterator[StreamEvent]:
    """The events that accumulate back into ``response``.

    With ``chunk_chars`` the text and each call's argument JSON are cut into
    pieces of that many characters, which is how the mock providers stream
    deterministically. Without it each arrives whole, which is how a provider
    with no streaming of its own can still sit behind a streaming interface.
    """
    if chunk_chars is not None and chunk_chars < 1:
        raise ValueError("chunk_chars must be at least 1")
    yield StreamStart(model=response.model, provider=response.provider, route=response.route)
    if response.message.text:
        for piece in _pieces(response.message.text, chunk_chars):
            yield TextDelta(text=piece)
    for index, call in enumerate(response.message.tool_calls):
        yield ToolCallStart(index=index, id=call.id, name=call.name)
        for piece in _pieces(json.dumps(call.arguments, allow_nan=False), chunk_chars):
            yield ToolCallArgumentsDelta(index=index, fragment=piece)
        yield ToolCallEnd(index=index)
    yield StreamUsage(
        input_tokens=response.usage.input_tokens, output_tokens=response.usage.output_tokens
    )
    yield StreamStop(stop_reason=response.stop_reason)
