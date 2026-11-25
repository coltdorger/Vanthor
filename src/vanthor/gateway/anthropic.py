"""Anthropic adapter: hosted models through the Messages API (ADR-0014).

This is VANTHOR's first hosted provider and the first adapter built on a
vendor SDK. It follows the same contract as the Ollama adapter (ADR-0011):

* It translates :mod:`vanthor.core.messages` types to the Messages API and
  back. Nothing SDK-shaped leaves this module.
* Every failure leaves as a :class:`ProviderError` (the call failed) or an
  :class:`InvalidModelResponse` (the call worked but the answer is unusable).
  SDK and transport exceptions never escape, and they are not even kept as
  the ``__cause__`` of what is raised, because an SDK exception holds the
  request, and the request holds the API key.
* It classifies failures and never retries. The SDK's own retries are turned
  off (``max_retries=0``) so the runtime's retry budget stays the only one
  (ADR-0012).

Two things are different from Ollama, and both are deliberate:

* **The SDK is optional.** This is the only module that may import
  ``anthropic``, and it does so inside functions, so ``import vanthor`` and
  ``import vanthor.gateway`` work without the extra installed. Selecting the
  provider without the SDK is a :class:`ConfigurationError` that says how to
  install it.
* **There is a credential.** The API key is held in a ``SecretStr``, is never
  put in a message, an event or a ``repr``, and is scrubbed from any text the
  API sends back before that text is quoted.

``complete()`` uses the non-streaming API. The SDK builds and sends the
request and classifies failures. The reply body is read by this module, under
a size cap, and parsed with the same strict JSON rules as every adapter, and
its fields are checked one by one (the SDK would not validate them either).
``stream()`` (ADR-0013) reads the API's server-sent events through the SDK and
maps them to VANTHOR's stream events. The SDK is async, so neither path needs
a worker thread.
"""

from __future__ import annotations

import asyncio
import json
import ssl
from collections.abc import AsyncIterator, Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from pydantic import SecretStr, ValidationError

from vanthor.core.errors import (
    ConfigurationError,
    InvalidModelResponse,
    ProviderError,
    VanthorError,
)
from vanthor.core.messages import MAX_TOKEN_COUNT, Message, Role, ToolCall, Usage
from vanthor.gateway.adapter_support import (
    MAX_ERROR_DETAIL_CHARS,
    clip_detail,
    is_retryable_status,
    new_tool_call_id,
    normalize_base_url,
    strict_json_loads,
)
from vanthor.gateway.provider import ModelRequest, ModelResponse, StopReason
from vanthor.gateway.streaming import (
    DEFAULT_MAX_STREAM_CHARS,
    StreamEvent,
    StreamStart,
    StreamStop,
    StreamUsage,
    TextDelta,
    ToolCallArgumentsDelta,
    ToolCallEnd,
    ToolCallStart,
)

if TYPE_CHECKING:
    from anthropic import AsyncAnthropic
    from anthropic.types import (
        MessageParam,
        TextBlockParam,
        ToolParam,
        ToolResultBlockParam,
        ToolUseBlockParam,
    )

PROVIDER_NAME = "anthropic"
DEFAULT_BASE_URL = "https://api.anthropic.com"
DEFAULT_TIMEOUT_SECONDS = 60.0
# A Messages reply is a few kilobytes. The cap exists so a broken or hostile
# server (or gateway) cannot make the harness buffer an unbounded body.
DEFAULT_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
INSTALL_HINT = (
    "the anthropic provider needs the Anthropic SDK, which is an optional extra: "
    "install it with `uv sync --extra anthropic` (or `pip install 'vanthor[anthropic]'`)"
)
_MAX_ID_CHARS = 128
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_REDACTED = "[redacted]"

# What the API's stop reasons mean for VANTHOR (ADR-0014 section 5).
_TRUNCATED = frozenset({"max_tokens", "model_context_window_exceeded"})
_FINISHED = frozenset({"end_turn", "stop_sequence"})
# Content blocks that carry no answer. Reasoning is not part of VANTHOR's
# message type yet, so it is dropped in both directions.
_IGNORED_BLOCKS = frozenset({"thinking", "redacted_thinking"})
# Error types the API can report *inside* a stream that was opened with a 200.
_RETRYABLE_STREAM_ERRORS = frozenset(
    {"overloaded_error", "api_error", "rate_limit_error", "timeout_error"}
)
# HTTP-library failures that happen before a request is sent.
_BEFORE_SENDING = frozenset({"ConnectError", "ConnectTimeout", "PoolTimeout"})
_PROXY_SCHEMES = ("all://", "http://", "https://")
_TRANSPORT_PACKAGES = frozenset({"httpx2", "httpcore2", "httpx", "httpcore"})


def require_sdk() -> None:
    """Fail with installation advice if the optional SDK is not importable."""
    try:
        import anthropic  # noqa: F401
    except ImportError:
        # Raised below, outside the handler, so the message is all there is.
        pass
    else:
        return
    raise ConfigurationError(INSTALL_HINT)


def normalize_anthropic_base_url(url: str) -> str:
    """Validate the API base URL. Raises :class:`ValueError`.

    On top of the shared rules, plain ``http://`` is only accepted for a
    loopback host. Every request carries the API key, so an unencrypted URL to
    anywhere else would send the key in the clear.
    """
    normalized = normalize_base_url(url)
    parts = urlsplit(normalized)
    if parts.scheme != "https" and parts.hostname not in _LOOPBACK_HOSTS:
        raise ValueError("base URL must use https:// (http:// is only allowed for a local host)")
    return normalized


class AnthropicProvider:
    """A :class:`~vanthor.gateway.provider.ModelProvider` backed by Anthropic's API."""

    def __init__(
        self,
        *,
        api_key: str | SecretStr,
        base_url: str = DEFAULT_BASE_URL,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        id_factory: Callable[[], str] = new_tool_call_id,
    ) -> None:
        require_sdk()
        secret = api_key if isinstance(api_key, SecretStr) else SecretStr(api_key)
        if not secret.get_secret_value().strip():
            raise ConfigurationError("the Anthropic API key must not be empty")
        try:
            self._base_url = normalize_anthropic_base_url(base_url)
        except ValueError as exc:
            raise ConfigurationError(f"invalid Anthropic base URL: {exc}") from exc
        if timeout_seconds <= 0:
            raise ConfigurationError("the Anthropic timeout must be greater than zero")
        if max_response_bytes <= 0:
            raise ConfigurationError("the Anthropic response size cap must be greater than zero")
        self._api_key = secret
        self._max_response_bytes = max_response_bytes
        self._timeout = float(timeout_seconds)
        self._id_factory = id_factory

    def __repr__(self) -> str:
        # Spelled out so nobody adds the key to it by "improving" a default.
        return f"AnthropicProvider(base_url={self._base_url!r}, timeout_seconds={self._timeout:g})"

    @property
    def name(self) -> str:
        return PROVIDER_NAME

    @property
    def base_url(self) -> str:
        return self._base_url

    async def complete(self, request: ModelRequest) -> ModelResponse:
        failure: VanthorError
        try:
            params = self._encode_request(request)
            # The SDK hands over the reply before reading its body, so the
            # body can be read here under the size cap.
            async with (
                self._client() as client,
                asyncio.timeout(self._timeout),
                client.messages.with_streaming_response.create(**params) as reply,
            ):
                raw = await self._read_capped(reply)
            return self._decode_message(self._parse_body(raw), request)
        except VanthorError:
            raise
        except Exception as exc:
            failure = self._map_error(exc)
        # Raised after the handler has finished, so the SDK exception (which
        # references the request and its Authorization header) is neither the
        # __cause__ nor the __context__ of what the runtime receives.
        raise failure

    async def stream(self, request: ModelRequest) -> AsyncIterator[StreamEvent]:
        """Yield the response as it is generated (ADR-0013).

        The same request as :meth:`complete` with ``stream=True``. The SDK
        parses the server-sent events. This method maps them one by one and
        keeps the whole stream inside the provider timeout.
        """
        failure: VanthorError
        try:
            params = self._encode_request(request)
            decoder = _StreamDecoder(self._id_factory, self._label, request.model)
            deadline = asyncio.get_running_loop().time() + self._timeout
            async with self._client() as client:
                async with asyncio.timeout_at(deadline):
                    sdk_stream = await client.messages.create(**params, stream=True)
                try:
                    iterator = aiter(sdk_stream)
                    while not decoder.done:
                        try:
                            # The deadline is applied to each wait, not held
                            # open across a yield: a timeout must only ever
                            # interrupt this adapter's own awaits.
                            async with asyncio.timeout_at(deadline):
                                sdk_event = await anext(iterator)
                        except StopAsyncIteration:
                            break
                        for event in decoder.feed(sdk_event):
                            yield event
                finally:
                    await sdk_stream.close()
            if decoder.done:
                return
            if not decoder.started:
                # A complete body with no events in it at all: an HTML error
                # page or a plain JSON object where a stream should be.
                raise InvalidModelResponse(
                    "anthropic answered a streaming request with something that is not "
                    "an event stream"
                )
            # The body ended without message_stop. That is a cut connection,
            # not a malformed answer.
            raise ProviderError(
                "anthropic closed the stream before the response was complete",
                retryable=True,
                unmetered=True,  # the request was answered, and the answer was lost
            )
        except VanthorError:
            raise
        except Exception as exc:
            failure = self._map_error(exc)
        raise failure

    async def _read_capped(self, reply: Any) -> bytes:
        """Read a reply body, refusing one that is larger than the cap."""
        declared = reply.headers.get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > self._max_response_bytes:
            raise self._too_large()
        chunks: list[bytes] = []
        total = 0
        async for chunk in reply.iter_bytes():
            total += len(chunk)
            if total > self._max_response_bytes:
                raise self._too_large()
            chunks.append(chunk)
        return b"".join(chunks)

    def _too_large(self) -> InvalidModelResponse:
        return InvalidModelResponse(
            f"anthropic response exceeded the {self._max_response_bytes}-byte limit"
        )

    @staticmethod
    def _parse_body(raw: bytes) -> object:
        # Strict JSON, as for every adapter (ADR-0011): no NaN or Infinity,
        # and a nesting bomb is an invalid response, not a RecursionError.
        try:
            return strict_json_loads(raw)
        except ValueError as exc:
            raise InvalidModelResponse("anthropic response was not valid JSON") from exc

    # -------------------------------------------------------------- client
    def _client(self) -> AsyncAnthropic:
        """A fresh SDK client for one call.

        One client per call, closed when the call ends: an async HTTP client
        belongs to the event loop it was created on, and a provider object can
        outlive a loop (``run_sync`` starts a new one for every run). A model
        call takes seconds, so one more TLS handshake is not what it waits on.
        """
        import anthropic

        return anthropic.AsyncAnthropic(
            # Passing the key explicitly also stops the SDK from looking for
            # other credentials (auth tokens, profiles) in the environment.
            api_key=self._api_key.get_secret_value(),
            base_url=self._base_url,
            timeout=self._timeout,
            # The runtime owns the one retry budget (ADR-0012). The SDK's
            # default of two silent retries would multiply it.
            max_retries=0,
            # No tracing side channel for prompts and responses.
            open_telemetry=False,
            # As for Ollama (ADR-0011): no redirects, and no proxy taken from
            # the environment, so the key and the prompt only ever go to the
            # configured base URL. The SDK's client reads the proxy variables
            # itself, whatever trust_env says, so each scheme is also mapped
            # to "no proxy" explicitly. A test holds this in place.
            http_client=anthropic.DefaultAsyncHttpxClient(
                follow_redirects=False, trust_env=False, mounts=dict.fromkeys(_PROXY_SCHEMES)
            ),
        )

    # ------------------------------------------------------------ encoding
    def _encode_request(self, request: ModelRequest) -> dict[str, Any]:
        system = [request.system] if request.system else []
        messages: list[MessageParam] = []
        for message in request.messages:
            if message.role is Role.SYSTEM:
                # The Messages API takes instructions as one top-level value.
                system.append(message.text or "")
                continue
            encoded = self._encode_message(message)
            if encoded is not None:
                messages.append(encoded)
        params: dict[str, Any] = {
            "model": request.model,
            "max_tokens": request.max_output_tokens,
            "messages": messages,
        }
        if system:
            params["system"] = "\n\n".join(system)
        if request.tools:
            tools: list[ToolParam] = [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "input_schema": tool.input_schema,
                }
                for tool in request.tools
            ]
            params["tools"] = tools
        return params

    @staticmethod
    def _encode_message(message: Message) -> MessageParam | None:
        if message.role is Role.TOOL:
            # Tool results travel in a user turn, all results of one assistant
            # turn together. Splitting them over several messages teaches the
            # model to stop asking for tools in parallel.
            results: list[ToolResultBlockParam] = [
                {
                    "type": "tool_result",
                    "tool_use_id": result.tool_call_id,
                    "content": result.content,
                    "is_error": result.is_error,
                }
                for result in message.tool_results
            ]
            return {"role": "user", "content": results}
        if message.role is Role.USER:
            return {"role": "user", "content": message.text or ""}
        blocks: list[TextBlockParam | ToolUseBlockParam] = []
        if message.text:
            blocks.append({"type": "text", "text": message.text})
        blocks.extend(
            {"type": "tool_use", "id": call.id, "name": call.name, "input": call.arguments}
            for call in message.tool_calls
        )
        if not blocks:
            return None  # the API rejects an assistant turn with no content
        return {"role": "assistant", "content": blocks}

    # ------------------------------------------------------------ decoding
    def _decode_message(self, message: object, request: ModelRequest) -> ModelResponse:
        # `message` is parsed JSON from the network (or, in a stream, an SDK
        # object built without validation). Either way nothing about its
        # shape is known yet, so every field is checked before it is used.
        if _field(message, "type") != "message" or _field(message, "role") != "assistant":
            raise InvalidModelResponse("anthropic response was not an assistant message")
        content = _field(message, "content")
        if not isinstance(content, list):
            raise InvalidModelResponse("anthropic response had no content list")

        texts: list[str] = []
        calls: list[ToolCall] = []
        seen: set[str] = set()
        for block in content:
            block_type = _field(block, "type")
            if block_type == "text":
                text = _field(block, "text")
                if not isinstance(text, str):
                    raise InvalidModelResponse("anthropic text block had no text")
                texts.append(text)
            elif block_type == "tool_use":
                arguments = _field(block, "input")
                if not isinstance(arguments, dict):
                    raise InvalidModelResponse(
                        "anthropic tool call arguments were not a JSON object"
                    )
                try:
                    calls.append(
                        ToolCall(
                            id=_usable_id(_field(block, "id"), seen, self._id_factory),
                            name=_field(block, "name"),
                            arguments=arguments,
                        )
                    )
                except ValidationError as exc:
                    raise InvalidModelResponse("anthropic tool call was malformed") from exc
            elif block_type not in _IGNORED_BLOCKS:
                raise InvalidModelResponse(
                    f"anthropic returned an unsupported content block ({self._label(block_type)})"
                )

        stop_reason = _decode_stop_reason(message, self._label, has_calls=bool(calls))
        if stop_reason is StopReason.MAX_TOKENS:
            # A tool call in a truncated response may be cut off part way
            # through its arguments. It is never passed on.
            calls = []
        text = "".join(texts)
        usage = _field(message, "usage")
        try:
            return ModelResponse(
                message=Message.assistant(
                    text=text if text.strip() else None, tool_calls=tuple(calls)
                ),
                stop_reason=stop_reason,
                usage=Usage(
                    input_tokens=_input_tokens(usage) or 0,
                    output_tokens=_token_count(_field(usage, "output_tokens")),
                ),
                # The model that was asked for, not the "model" field of the
                # reply. The name selects the price (ADR-0012), and a server
                # must not be able to pick the price it is charged at.
                model=request.model,
            )
        except ValidationError as exc:
            raise InvalidModelResponse(
                "anthropic response did not fit the provider-independent response shape"
            ) from exc

    # -------------------------------------------------------------- errors
    def _map_error(self, exc: Exception) -> VanthorError:
        """Classify an SDK, transport or timeout failure (ADR-0011 section 3)."""
        import anthropic

        # A request that never reached the API did no work. Any other
        # transport failure may have: the request went out and the answer was
        # lost, so the attempt is unmetered rather than free (ADR-0012).
        sent = not _never_connected(exc)
        timed_out = ProviderError(
            f"anthropic request timed out after {self._timeout:g}s",
            retryable=True,
            unmetered=sent,
        )
        if isinstance(exc, TimeoutError | anthropic.APITimeoutError):
            return timed_out
        if isinstance(exc, anthropic.APIConnectionError) or _is_transport_error(exc):
            if _caused_by(exc, ssl.SSLCertVerificationError):
                # A certificate problem does not fix itself between attempts.
                return ProviderError(
                    f"anthropic TLS certificate verification failed for {self._base_url}",
                    retryable=False,
                )
            if _caused_by(exc, TimeoutError) or "Timeout" in type(exc).__name__:
                return timed_out
            return ProviderError(
                f"connection to anthropic at {self._base_url} failed "
                f"({type(_root_cause(exc)).__name__})",
                retryable=True,
                unmetered=sent,
            )
        if isinstance(exc, anthropic.APIStatusError):
            return self._status_error(exc)
        if isinstance(exc, anthropic.APIResponseValidationError | json.JSONDecodeError):
            return InvalidModelResponse("anthropic response was not valid JSON")
        # Reaching this means a bug in this adapter or an SDK failure it does
        # not know. Not retryable: the same input would fail the same way.
        return ProviderError(
            f"anthropic adapter failed unexpectedly ({type(exc).__name__})", retryable=False
        )

    def _status_error(self, exc: Any) -> ProviderError:
        status = exc.status_code if isinstance(exc.status_code, int) else 0
        error_type = exc.type if isinstance(exc.type, str) else ""
        detail = self._scrub(exc.api_message) if isinstance(exc.api_message, str) else ""
        if status == 200:
            # An error event inside a stream that had already answered 200.
            # The API had started on the request, so work may have been done.
            message = f"anthropic reported an error during the stream ({self._label(error_type)})"
            retryable = error_type in _RETRYABLE_STREAM_ERRORS
            unmetered = True
        else:
            message = f"anthropic returned HTTP {status}"
            retryable = is_retryable_status(status)
            unmetered = False  # an error status: no work was done (ADR-0012)
        if exc.response.headers.get("x-should-retry") == "false":
            retryable = False  # the API says the same request will fail again
        if detail:
            message += f": {detail}"
        if status == 401:
            message += " (check ANTHROPIC_API_KEY)"
        elif status == 404:
            message += " (is VANTHOR_MODEL a model this API key can use?)"
        return ProviderError(message, retryable=retryable, unmetered=unmetered)

    def _scrub(self, text: str, limit: int = MAX_ERROR_DETAIL_CHARS) -> str:
        """Provider text, made safe to quote: no key, no control characters, bounded.

        The key is removed before the text is shortened, so a cut can't leave
        part of it behind.
        """
        return clip_detail(text.replace(self._api_key.get_secret_value(), _REDACTED), limit)

    def _label(self, value: object) -> str:
        """An untrusted identifier (a block type, a stop reason), safe to quote."""
        return self._scrub(value, 40) if isinstance(value, str) and value else "none"


class _StreamDecoder:
    """Turns the SDK's Messages stream events into VANTHOR stream events.

    Text is passed on as it arrives. Tool-call events are held back until the
    stop reason is known, because a response that ran out of tokens may end in
    the middle of a call, and such a call must not reach the accumulator as if
    it were complete. Holding them costs nothing: tool-call fragments are not
    shown to anyone (ADR-0013 section 4).
    """

    def __init__(
        self, id_factory: Callable[[], str], label: Callable[[object], str], model: str
    ) -> None:
        self._id_factory = id_factory
        self._model = model  # the model that was asked for (ADR-0012)
        self._label = label  # makes an untrusted identifier safe to quote
        self.started = False
        self._blocks: dict[int, str] = {}  # API block index -> "text" | "tool" | "ignored"
        self._call_index: dict[int, int] = {}  # API block index -> tool-call index
        self._seen_ids: set[str] = set()
        self._held: list[StreamEvent] = []
        self._held_chars = 0
        self._final: object = None  # the message_delta event's delta, once seen
        self.done = False

    def feed(self, event: object) -> list[StreamEvent]:
        try:
            return self._decode(event)
        except ValidationError as exc:
            raise InvalidModelResponse("anthropic tool call was malformed") from exc

    def _decode(self, event: object) -> list[StreamEvent]:
        kind = _field(event, "type")
        if kind == "message_start":
            if self.started:
                raise InvalidModelResponse("anthropic stream started twice")
            self.started = True
            return [
                StreamStart(model=self._model),
                _usage_event(_field(_field(event, "message"), "usage")),
            ]
        if not self.started:
            raise InvalidModelResponse("anthropic stream did not begin with message_start")
        if kind == "content_block_start":
            return self._block_start(_index(event), _field(event, "content_block"))
        if kind == "content_block_delta":
            return self._block_delta(_index(event), _field(event, "delta"))
        if kind == "content_block_stop":
            index = _index(event)
            if self._block_kind(index) == "tool":
                self._held.append(ToolCallEnd(index=self._call_index[index]))
            return []
        if kind == "message_delta":
            self._final = _field(event, "delta")
            return [_usage_event(_field(event, "usage"))]
        if kind == "message_stop":
            return self._stop()
        raise InvalidModelResponse(f"anthropic stream sent an unknown event ({self._label(kind)})")

    def _block_start(self, index: int, block: object) -> list[StreamEvent]:
        if index in self._blocks:
            raise InvalidModelResponse("anthropic stream started the same content block twice")
        block_type = _field(block, "type")
        if block_type == "text":
            self._blocks[index] = "text"
            text = _field(block, "text")
            return [TextDelta(text=text)] if isinstance(text, str) and text else []
        if block_type == "tool_use":
            self._blocks[index] = "tool"
            call = self._call_index[index] = len(self._call_index)
            self._held.append(
                ToolCallStart(
                    index=call,
                    id=_usable_id(_field(block, "id"), self._seen_ids, self._id_factory),
                    name=_field(block, "name"),
                )
            )
            initial = _field(block, "input")
            if isinstance(initial, dict) and initial:
                # The API starts a streamed call with an empty input and sends
                # the arguments as deltas. Arguments that arrive whole here
                # travel as JSON text, like any other fragment.
                self._hold_fragment(call, json.dumps(initial, allow_nan=False))
            return []
        if block_type in _IGNORED_BLOCKS:
            self._blocks[index] = "ignored"
            return []
        raise InvalidModelResponse(
            f"anthropic returned an unsupported content block ({self._label(block_type)})"
        )

    def _block_delta(self, index: int, delta: object) -> list[StreamEvent]:
        block_kind = self._block_kind(index)
        delta_type = _field(delta, "type")
        if block_kind == "ignored":
            return []
        if block_kind == "text" and delta_type == "text_delta":
            text = _field(delta, "text")
            if not isinstance(text, str):
                raise InvalidModelResponse("anthropic text delta had no text")
            return [TextDelta(text=text)] if text else []
        if block_kind == "text" and delta_type == "citations_delta":
            return []  # citations are not requested and not represented
        if block_kind == "tool" and delta_type == "input_json_delta":
            fragment = _field(delta, "partial_json")
            if not isinstance(fragment, str):
                raise InvalidModelResponse("anthropic tool call delta had no JSON text")
            self._hold_fragment(self._call_index[index], fragment)
            return []
        raise InvalidModelResponse(
            f"anthropic stream sent a delta that does not fit its block ({self._label(delta_type)})"
        )

    def _block_kind(self, index: int) -> str:
        kind = self._blocks.get(index)
        if kind is None:
            raise InvalidModelResponse("anthropic stream referred to a block it never started")
        return kind

    def _hold_fragment(self, call: int, fragment: str) -> None:
        self._held_chars += len(fragment)
        if self._held_chars > DEFAULT_MAX_STREAM_CHARS:
            raise InvalidModelResponse(
                f"streamed response exceeded the {DEFAULT_MAX_STREAM_CHARS}-character limit"
            )
        self._held.append(ToolCallArgumentsDelta(index=call, fragment=fragment))

    def _stop(self) -> list[StreamEvent]:
        if self._final is None:
            raise InvalidModelResponse("anthropic stream stopped without a stop reason")
        stop_reason = _decode_stop_reason(
            self._final, self._label, has_calls=bool(self._call_index)
        )
        self.done = True
        # A truncated response drops its tool calls, as in complete().
        held = [] if stop_reason is StopReason.MAX_TOKENS else self._held
        return [*held, StreamStop(stop_reason=stop_reason)]


def _field(source: object, name: str) -> Any:
    """Read ``name`` from an SDK object, or from a plain dict.

    The SDK falls back to dicts and loosely built objects for data it does not
    recognize, so a missing field is ``None`` here rather than an exception.
    """
    if isinstance(source, dict):
        return source.get(name)
    return getattr(source, name, None)


def _index(event: object) -> int:
    index = _field(event, "index")
    if not isinstance(index, int) or isinstance(index, bool) or index < 0:
        raise InvalidModelResponse("anthropic stream event had no block index")
    return index


def _usable_id(candidate: object, seen: set[str], id_factory: Callable[[], str]) -> str:
    """The API's tool-call ID, or a generated one if it can't be used (ADR-0011).

    VANTHOR sends its own history back, so a replaced ID stays consistent
    between the tool call and its result.
    """
    if isinstance(candidate, str) and 0 < len(candidate) <= _MAX_ID_CHARS and candidate not in seen:
        call_id = candidate
    else:
        call_id = id_factory()
    seen.add(call_id)
    return call_id


def _decode_stop_reason(
    source: object, quote: Callable[[object], str], *, has_calls: bool
) -> StopReason:
    """Map the API's ``stop_reason`` (on a message or a message delta).

    ``quote`` makes an untrusted identifier safe to put in an error message.
    """
    label = _field(source, "stop_reason")
    if label in _TRUNCATED:
        return StopReason.MAX_TOKENS
    if label == "refusal":
        # The model declined. That is not a transient condition and not a
        # malformed answer, and it must not silently move to another route.
        category = _field(_field(source, "stop_details"), "category")
        suffix = f" (category: {quote(category)})" if isinstance(category, str) else ""
        # The API answered, and may bill for it, but the answer's token counts
        # are discarded with it. So the attempt is unmetered, not free.
        raise ProviderError(
            f"anthropic declined the request{suffix}", retryable=False, unmetered=True
        )
    if has_calls:
        # What the response contains decides, as for every adapter (ADR-0011).
        return StopReason.TOOL_USE
    if label == "tool_use":
        return StopReason.TOOL_USE  # with no calls: the runtime rejects it
    if label in _FINISHED:
        return StopReason.END_TURN
    raise InvalidModelResponse(f"anthropic returned an unsupported stop reason ({quote(label)})")


def _token_count(value: object) -> int:
    """A missing or nonsensical count becomes 0 rather than failing the run.

    A count too large to be real is different (ADR-0011): no number could
    stand in for it, and a server that sends one is broken or hostile, so the
    response is rejected.
    """
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        return 0
    if value > MAX_TOKEN_COUNT:
        raise InvalidModelResponse("anthropic reported an impossibly large token count")
    return value


def _input_tokens(usage: object) -> int | None:
    """Total input tokens, or ``None`` if the API did not report any.

    The API reports cached input separately from ``input_tokens``. VANTHOR
    does not use prompt caching, so the extra counts are normally absent, but
    they are input the model read, so they are added rather than lost.
    """
    if not isinstance(_field(usage, "input_tokens"), int):
        return None
    total = sum(
        _token_count(_field(usage, name))
        for name in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    )
    return _token_count(total)  # three plausible counts can still add up to an absurd one


def _usage_event(usage: object) -> StreamUsage:
    output = _field(usage, "output_tokens")
    return StreamUsage(
        input_tokens=_input_tokens(usage),
        output_tokens=_token_count(output) if isinstance(output, int) else None,
    )


def _root_cause(exc: BaseException) -> BaseException:
    seen = {id(exc)}
    while exc.__cause__ is not None and id(exc.__cause__) not in seen:
        exc = exc.__cause__
        seen.add(id(exc))
    return exc


def _caused_by(exc: BaseException, kind: type[BaseException]) -> bool:
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        if isinstance(current, kind):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


def _never_connected(exc: BaseException) -> bool:
    """Whether ``exc`` shows that the request was never sent.

    True for a refused connection, a connection or pool timeout and a TLS
    failure: all of them happen before any byte of the request leaves. The
    HTTP library's classes are recognized by name, as below.
    """
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        if isinstance(current, ConnectionRefusedError | ssl.SSLCertVerificationError):
            return True
        if type(current).__name__ in _BEFORE_SENDING:
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


def _is_transport_error(exc: BaseException) -> bool:
    """Whether ``exc`` is a network failure from the SDK's HTTP library.

    The SDK wraps these when a request fails to start, but not when a stream
    breaks while it is being read. They are recognized by class name so this
    module does not import the HTTP library the SDK happens to use.
    """
    return any(
        cls.__module__.split(".")[0] in _TRANSPORT_PACKAGES and cls.__name__ == "TransportError"
        for cls in type(exc).__mro__
    )
