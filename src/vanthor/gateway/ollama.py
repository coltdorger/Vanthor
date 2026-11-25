"""Ollama adapter: local models through Ollama's ``/api/chat`` HTTP API.

This is the first real provider adapter, and it follows ADR-0011:

* It translates :mod:`vanthor.core.messages` types to Ollama's wire format
  and back. Nothing Ollama-shaped leaves this module.
* Every failure leaves as a :class:`ProviderError` (the call failed) or an
  :class:`InvalidModelResponse` (the call worked but the answer is unusable).
  Raw ``urllib``/``socket``/``json`` exceptions never escape.
* It has no dependencies beyond the standard library. The blocking HTTP call
  runs in a worker thread (``asyncio.to_thread``) so the event loop, and with
  it the runtime's timeout and cancellation, keeps working while a slow local
  model thinks.

``complete()`` uses the non-streaming API. ``stream()`` (ADR-0013) asks for
``"stream": true`` and reads the newline-delimited JSON reply line by line.
The socket is still read by a blocking ``urllib`` call, in one worker thread
that owns the connection from open to close and hands each line to the event
loop. Both paths share the request encoding, the transport error mapping and
the size and time caps.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import ssl
import threading
import time
import urllib.error
import urllib.request
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any
from urllib.parse import urlsplit

from pydantic import ValidationError

from vanthor.core.errors import (
    ConfigurationError,
    InvalidModelResponse,
    ProviderError,
    VanthorError,
)
from vanthor.core.messages import Message, Role, ToolCall, Usage
from vanthor.gateway.adapter_support import (
    clip_detail,
    is_retryable_status,
    new_tool_call_id,
    strict_json_loads,
)
from vanthor.gateway.provider import ModelRequest, ModelResponse, StopReason
from vanthor.gateway.streaming import (
    StreamEvent,
    StreamStart,
    StreamStop,
    StreamUsage,
    TextDelta,
    ToolCallArgumentsDelta,
    ToolCallEnd,
    ToolCallStart,
)

# 127.0.0.1 rather than "localhost": Ollama listens on IPv4 by default, and on
# some systems (notably Windows) "localhost" tries IPv6 first and stalls.
DEFAULT_BASE_URL = "http://127.0.0.1:11434"
DEFAULT_TIMEOUT_SECONDS = 60.0
# A chat response is a few kilobytes. The cap exists so a broken or hostile
# server cannot make the harness buffer an unbounded body.
DEFAULT_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_MAX_ERROR_BODY_BYTES = 64 * 1024
_READ_CHUNK_BYTES = 64 * 1024
_MAX_ID_CHARS = 128
_ALLOWED_SCHEMES = ("http", "https")


def normalize_base_url(url: str) -> str:
    """Validate a provider base URL and return it without a trailing slash.

    Raises :class:`ValueError` so it can be used both as a settings validator
    and by the adapter's constructor. Only ``http`` and ``https`` are accepted:
    ``urllib`` can also open ``file:`` and ``ftp:`` URLs, and a configuration
    value must never be able to turn a model call into a local file read.
    """
    candidate = url.strip()
    try:
        parts = urlsplit(candidate)
        _ = parts.port  # reading .port is what validates it
    except ValueError as exc:
        raise ValueError(f"base URL is not a valid URL: {exc}") from exc
    if parts.scheme not in _ALLOWED_SCHEMES:
        raise ValueError("base URL must start with http:// or https://")
    if not parts.hostname:
        raise ValueError("base URL must include a host")
    if parts.username is not None or parts.password is not None:
        # Credentials in a URL end up in logs and error messages.
        raise ValueError("base URL must not contain credentials")
    if parts.query or parts.fragment:
        raise ValueError("base URL must not contain a query string or fragment")
    return candidate.rstrip("/")


def _build_opener() -> urllib.request.OpenerDirector:
    """An opener that can do exactly one thing: plain HTTP(S) requests.

    ``urllib.request.urlopen`` installs handlers for ``file:``, ``ftp:`` and
    ``data:`` URLs, follows redirects, and routes through whatever proxy the
    environment names. None of that is wanted here:

    * no redirect handler, so a 3xx is an error instead of a silent hop to a
      different host or scheme;
    * no proxy handler, so prompts go straight to the configured base URL and
      a stray ``HTTP_PROXY`` variable cannot reroute them;
    * no ``file``/``ftp``/``data`` handlers at all.
    """
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.HTTPHandler(),
        urllib.request.HTTPSHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
    ):
        opener.add_handler(handler)
    return opener


class OllamaProvider:
    """A :class:`~vanthor.gateway.provider.ModelProvider` backed by Ollama."""

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        id_factory: Callable[[], str] = new_tool_call_id,
    ) -> None:
        try:
            self._base_url = normalize_base_url(base_url)
        except ValueError as exc:
            raise ConfigurationError(f"invalid Ollama base URL: {exc}") from exc
        if timeout_seconds <= 0:
            raise ConfigurationError("the Ollama timeout must be greater than zero")
        if max_response_bytes <= 0:
            raise ConfigurationError("the Ollama response size cap must be greater than zero")
        self._chat_url = f"{self._base_url}/api/chat"
        self._timeout = float(timeout_seconds)
        self._max_response_bytes = max_response_bytes
        self._id_factory = id_factory
        self._opener = _build_opener()

    @property
    def name(self) -> str:
        return "ollama"

    @property
    def base_url(self) -> str:
        return self._base_url

    async def complete(self, request: ModelRequest) -> ModelResponse:
        try:
            body = json.dumps(self._encode_request(request), allow_nan=False).encode("utf-8")
            raw = await asyncio.to_thread(self._post, body)
            return self._decode_response(raw, request)
        except VanthorError:
            raise
        except Exception as exc:
            # The last line of defense for "adapters never leak raw exceptions"
            # (ADR-0011). Reaching it means a bug in this adapter, so it is not
            # retryable: the same input would hit the same bug.
            raise ProviderError(
                f"ollama adapter failed unexpectedly ({type(exc).__name__})", retryable=False
            ) from exc

    async def stream(self, request: ModelRequest) -> AsyncIterator[StreamEvent]:
        """Yield the response as it is generated (ADR-0013).

        The same request as :meth:`complete` with ``"stream": true``. Ollama
        answers with one JSON object per line: text arrives in pieces, a tool
        call arrives whole in one line, and the last line (``"done": true``)
        carries the stop reason and the token counts.
        """
        try:
            body = json.dumps(self._encode_request(request, stream=True), allow_nan=False).encode(
                "utf-8"
            )
            loop = asyncio.get_running_loop()
            queue: asyncio.Queue[bytes | VanthorError | None] = asyncio.Queue()
            stop = threading.Event()

            def deliver(item: bytes | VanthorError | None) -> None:
                try:
                    loop.call_soon_threadsafe(queue.put_nowait, item)
                except RuntimeError:
                    stop.set()  # the event loop is gone, so nobody is listening

            # One thread owns the HTTP response from open to close. This side
            # only ever sets `stop`, so the connection is never touched from
            # two threads. Nothing awaits the thread: when the consumer walks
            # away it notices `stop` after its current read (at the latest
            # when the socket timeout fires) and closes the connection.
            loop.run_in_executor(None, self._pump_lines, body, deliver, stop)
            decoder = _StreamDecoder(self._id_factory)
            try:
                while not decoder.done:
                    item = await queue.get()
                    if item is None:
                        break
                    if isinstance(item, VanthorError):
                        raise item
                    for event in decoder.feed(item):
                        yield event
            finally:
                stop.set()
            if not decoder.done:
                # The body ended without the final "done" line. That is a cut
                # connection, not a malformed answer.
                raise ProviderError(
                    "ollama closed the stream before the response was complete", retryable=True
                )
        except VanthorError:
            raise
        except Exception as exc:
            raise ProviderError(
                f"ollama adapter failed unexpectedly ({type(exc).__name__})", retryable=False
            ) from exc

    # ------------------------------------------------------------ encoding
    def _encode_request(self, request: ModelRequest, *, stream: bool = False) -> dict[str, Any]:
        messages: list[dict[str, Any]] = []
        if request.system:
            messages.append({"role": "system", "content": request.system})
        for message in request.messages:
            messages.extend(self._encode_message(message))
        payload: dict[str, Any] = {
            "model": request.model,
            "messages": messages,
            "stream": stream,
            "options": {"num_predict": request.max_output_tokens},
        }
        if request.tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.input_schema,
                    },
                }
                for tool in request.tools
            ]
        return payload

    @staticmethod
    def _encode_message(message: Message) -> list[dict[str, Any]]:
        if message.role is Role.TOOL:
            # Ollama wants one "tool" message per result. It pairs results with
            # calls by position and tool name. Newer servers also understand
            # tool_call_id, and older ones ignore the extra field.
            return [
                {
                    "role": "tool",
                    "content": result.content,
                    "tool_name": result.tool_name,
                    "tool_call_id": result.tool_call_id,
                }
                for result in message.tool_results
            ]
        encoded: dict[str, Any] = {"role": message.role.value, "content": message.text or ""}
        if message.tool_calls:
            encoded["tool_calls"] = [
                {"id": call.id, "function": {"name": call.name, "arguments": call.arguments}}
                for call in message.tool_calls
            ]
        return [encoded]

    # ----------------------------------------------------------- transport
    def _post(self, body: bytes) -> bytes:
        """Blocking POST to ``/api/chat``. Runs in a worker thread."""
        return self._exchange(body, self._read_capped)

    def _pump_lines(
        self,
        body: bytes,
        deliver: Callable[[bytes | VanthorError | None], None],
        stop: threading.Event,
    ) -> None:
        """Blocking streamed POST. Runs in a worker thread for the whole stream.

        Every line of the reply is handed to ``deliver``. A failure is handed
        over as the exception to raise, and ``None`` marks the end. Nothing is
        raised from here, because nobody awaits this thread.
        """
        try:
            self._exchange(
                body, lambda response, deadline: self._read_lines(response, deadline, deliver, stop)
            )
        except VanthorError as exc:
            deliver(exc)
        except Exception as exc:
            deliver(
                ProviderError(
                    f"ollama adapter failed unexpectedly ({type(exc).__name__})", retryable=False
                )
            )
        finally:
            deliver(None)

    def _read_lines(
        self,
        response: http.client.HTTPResponse,
        deadline: float,
        deliver: Callable[[bytes], None],
        stop: threading.Event,
    ) -> None:
        """Split the body into lines as it arrives, under the same caps as
        :meth:`_read_capped`: the socket timeout bounds each read, the
        deadline bounds the whole stream, and the size cap bounds its bytes."""
        buffer = b""
        total = 0
        while not stop.is_set():
            if time.monotonic() > deadline:
                raise ProviderError(
                    f"ollama did not finish responding within {self._timeout:g}s", retryable=True
                )
            chunk = response.read1(_READ_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > self._max_response_bytes:
                raise self._too_large()
            *lines, buffer = (buffer + chunk).split(b"\n")
            for line in lines:
                if line.strip():
                    deliver(line)
        if buffer.strip() and not stop.is_set():
            deliver(buffer)  # a last line with no newline after it

    def _exchange[T](
        self, body: bytes, consume: Callable[[http.client.HTTPResponse, float], T]
    ) -> T:
        """POST ``body`` and let ``consume`` read the reply, mapping every
        transport failure to a :class:`ProviderError`."""
        # The scheme was restricted to http/https in the constructor, and the
        # opener has no handler for anything else.
        http_request = urllib.request.Request(  # noqa: S310
            self._chat_url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "vanthor",
            },
        )
        deadline = time.monotonic() + self._timeout
        try:
            with self._opener.open(http_request, timeout=self._timeout) as response:
                return consume(response, deadline)
        except urllib.error.HTTPError as exc:
            with exc:
                raise self._status_error(exc.code, exc) from exc
        except VanthorError:
            raise
        except (OSError, http.client.HTTPException) as exc:
            # URLError, timeouts, refused and reset connections are all OSError.
            raise self._transport_error(exc) from exc

    def _read_capped(self, response: http.client.HTTPResponse, deadline: float) -> bytes:
        header = response.headers.get("Content-Length")
        declared = int(header) if header is not None and header.isdigit() else None
        if declared is not None and declared > self._max_response_bytes:
            raise self._too_large()
        chunks: list[bytes] = []
        total = 0
        while True:
            # The socket timeout bounds each read. The deadline bounds the sum,
            # so a server that trickles bytes cannot hold the thread forever.
            if time.monotonic() > deadline:
                raise ProviderError(
                    f"ollama did not finish responding within {self._timeout:g}s", retryable=True
                )
            # read1 returns as soon as some bytes are available, so the
            # deadline above is checked between network reads.
            chunk = response.read1(_READ_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > self._max_response_bytes:
                raise self._too_large()
            chunks.append(chunk)
        if declared is not None and total < declared:
            raise ProviderError(
                "ollama closed the connection before the response was complete", retryable=True
            )
        return b"".join(chunks)

    def _too_large(self) -> InvalidModelResponse:
        return InvalidModelResponse(
            f"ollama response exceeded the {self._max_response_bytes}-byte limit"
        )

    def _status_error(self, status: int, error: urllib.error.HTTPError) -> ProviderError:
        detail = ""
        try:
            parsed = strict_json_loads(error.read(_MAX_ERROR_BODY_BYTES))
            if isinstance(parsed, dict) and isinstance(parsed.get("error"), str):
                detail = clip_detail(parsed["error"])
        except (OSError, ValueError, http.client.HTTPException):
            detail = ""  # the status code alone is enough to classify the failure
        message = f"ollama returned HTTP {status}"
        if detail:
            message += f": {detail}"
        if status == 404:
            message += " (is the model pulled? try `ollama pull <model>`)"
        return ProviderError(message, retryable=is_retryable_status(status))

    def _transport_error(self, exc: Exception) -> ProviderError:
        cause: object = exc
        if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, BaseException):
            cause = exc.reason
        if isinstance(cause, ssl.SSLCertVerificationError):
            # A certificate problem does not fix itself between attempts.
            return ProviderError(
                f"ollama TLS certificate verification failed for {self._base_url}",
                retryable=False,
            )
        if isinstance(cause, http.client.IncompleteRead):
            # A chunked body (every streamed reply) that ended mid-way.
            return ProviderError(
                "ollama closed the connection before the response was complete", retryable=True
            )
        if isinstance(cause, TimeoutError):
            return ProviderError(
                f"ollama request timed out after {self._timeout:g}s", retryable=True
            )
        if isinstance(cause, ConnectionRefusedError):
            return ProviderError(
                f"cannot connect to ollama at {self._base_url} (connection refused). "
                "Is Ollama running?",
                retryable=True,
            )
        return ProviderError(
            f"connection to ollama at {self._base_url} failed ({type(cause).__name__})",
            retryable=True,
        )

    # ------------------------------------------------------------ decoding
    def _decode_response(self, raw: bytes, request: ModelRequest) -> ModelResponse:
        try:
            data = strict_json_loads(raw)
        except ValueError as exc:
            raise InvalidModelResponse("ollama response was not valid JSON") from exc
        if not isinstance(data, dict):
            raise InvalidModelResponse("ollama response was not a JSON object")
        if isinstance(data.get("error"), str):
            # Ollama can report a failure in a 200 body.
            raise ProviderError(
                f"ollama reported an error: {clip_detail(data['error'])}", retryable=False
            )
        if data.get("done") is not True:
            raise InvalidModelResponse("ollama response was incomplete (done was not true)")
        wire_message = data.get("message")
        if not isinstance(wire_message, dict):
            raise InvalidModelResponse("ollama response had no message object")
        if wire_message.get("role") != "assistant":
            raise InvalidModelResponse("ollama response message was not from the assistant")

        content = wire_message.get("content")
        if content is not None and not isinstance(content, str):
            raise InvalidModelResponse("ollama response content was not a string")
        text = content if content and content.strip() else None
        calls = self._decode_tool_calls(wire_message.get("tool_calls"))
        stop_reason = self._decode_stop_reason(data.get("done_reason"), has_calls=bool(calls))
        model = data.get("model")
        try:
            return ModelResponse(
                message=Message.assistant(text=text, tool_calls=calls),
                stop_reason=stop_reason,
                usage=Usage(
                    input_tokens=_token_count(data.get("prompt_eval_count")),
                    output_tokens=_token_count(data.get("eval_count")),
                ),
                model=model if isinstance(model, str) and model else request.model,
            )
        except ValidationError as exc:
            raise InvalidModelResponse(
                "ollama response did not fit the provider-independent response shape"
            ) from exc

    def _decode_tool_calls(self, wire_calls: object) -> tuple[ToolCall, ...]:
        calls: list[ToolCall] = []
        for call_id, name, arguments in _wire_tool_calls(wire_calls, set(), self._id_factory):
            try:
                calls.append(
                    ToolCall(id=call_id, name=name, arguments=_decode_arguments(arguments))
                )
            except ValidationError as exc:
                raise InvalidModelResponse("ollama tool call was malformed") from exc
        return tuple(calls)

    @staticmethod
    def _decode_stop_reason(done_reason: object, *, has_calls: bool) -> StopReason:
        if has_calls:
            # Ollama reports "stop" even when the model asked for tools, so the
            # presence of tool calls is the signal, not done_reason.
            return StopReason.TOOL_USE
        if done_reason is None or done_reason == "stop":
            return StopReason.END_TURN
        if done_reason == "length":
            return StopReason.MAX_TOKENS
        shown = clip_detail(done_reason, 40) if isinstance(done_reason, str) else "non-string"
        raise InvalidModelResponse(f"ollama returned an unknown done_reason ({shown})")


def _wire_tool_calls(
    wire_calls: object, seen: set[str], id_factory: Callable[[], str]
) -> Iterator[tuple[str, str, object]]:
    """Yield ``(id, name, raw arguments)`` for each call in a wire ``tool_calls`` list.

    ``seen`` holds the IDs already used in this response. For a stream it
    outlives one line, so an ID can't repeat across lines either.
    """
    if wire_calls is None:
        return
    if not isinstance(wire_calls, list):
        raise InvalidModelResponse("ollama tool_calls was not a list")
    for wire_call in wire_calls:
        function = wire_call.get("function") if isinstance(wire_call, dict) else None
        if not isinstance(function, dict):
            raise InvalidModelResponse("ollama tool call had no function object")
        name = function.get("name")
        if not isinstance(name, str) or not name:
            raise InvalidModelResponse("ollama tool call had no function name")
        call_id = wire_call.get("id")
        if not isinstance(call_id, str) or not 0 < len(call_id) <= _MAX_ID_CHARS or call_id in seen:
            # Most Ollama versions send no ID. One that is missing, unusable
            # or repeated within the response is replaced, never trusted.
            call_id = id_factory()
        seen.add(call_id)
        yield call_id, name, function.get("arguments")


class _StreamDecoder:
    """Turns the lines of a streamed ``/api/chat`` reply into stream events."""

    def __init__(self, id_factory: Callable[[], str]) -> None:
        self._id_factory = id_factory
        self._started = False
        self._seen_ids: set[str] = set()
        self._calls = 0
        self.done = False

    def feed(self, line: bytes) -> list[StreamEvent]:
        try:
            data = strict_json_loads(line)
        except ValueError as exc:
            raise InvalidModelResponse("ollama stream line was not valid JSON") from exc
        if not isinstance(data, dict):
            raise InvalidModelResponse("ollama stream line was not a JSON object")
        if isinstance(data.get("error"), str):
            # Ollama reports a failure during generation as an error line.
            raise ProviderError(
                f"ollama reported an error: {clip_detail(data['error'])}", retryable=False
            )
        done = data.get("done") is True
        try:
            events = list(self._decode_line(data, done))
        except ValidationError as exc:
            raise InvalidModelResponse("ollama tool call was malformed") from exc
        self.done = done
        return events

    def _decode_line(self, data: dict[str, Any], done: bool) -> Iterator[StreamEvent]:
        wire_message = data.get("message")
        if wire_message is None and not done:
            raise InvalidModelResponse("ollama stream line had no message object")
        if wire_message is not None:
            if not isinstance(wire_message, dict):
                raise InvalidModelResponse("ollama stream line had no message object")
            if wire_message.get("role") != "assistant":
                raise InvalidModelResponse("ollama stream message was not from the assistant")
        if not self._started:
            self._started = True
            model = data.get("model")
            yield StreamStart(model=model if isinstance(model, str) and model else None)
        if wire_message is not None:
            content = wire_message.get("content")
            if content is not None and not isinstance(content, str):
                raise InvalidModelResponse("ollama stream content was not a string")
            if content:
                yield TextDelta(text=content)
            for call_id, name, arguments in _wire_tool_calls(
                wire_message.get("tool_calls"), self._seen_ids, self._id_factory
            ):
                index, self._calls = self._calls, self._calls + 1
                yield ToolCallStart(index=index, id=call_id, name=name)
                if arguments is not None:
                    # Ollama sends the arguments whole. They travel as JSON text
                    # so the accumulator validates them like any provider's.
                    yield ToolCallArgumentsDelta(
                        index=index,
                        fragment=arguments
                        if isinstance(arguments, str)
                        else json.dumps(arguments, allow_nan=False),
                    )
                yield ToolCallEnd(index=index)
        if done:
            yield StreamUsage(
                input_tokens=_token_count(data.get("prompt_eval_count")),
                output_tokens=_token_count(data.get("eval_count")),
            )
            yield StreamStop(
                stop_reason=OllamaProvider._decode_stop_reason(
                    data.get("done_reason"), has_calls=self._calls > 0
                )
            )


def _decode_arguments(arguments: object) -> dict[str, Any]:
    """Tool arguments must end up as a JSON object, whatever the model sent."""
    if arguments is None:
        return {}  # a tool with no parameters
    if isinstance(arguments, str):
        # The native API sends an object, but some models and compatibility
        # layers send the object encoded as a string.
        try:
            arguments = strict_json_loads(arguments)
        except ValueError as exc:
            raise InvalidModelResponse("ollama tool call arguments were not valid JSON") from exc
    if not isinstance(arguments, dict):
        raise InvalidModelResponse("ollama tool call arguments were not a JSON object")
    return arguments


def _token_count(value: object) -> int:
    """Ollama omits counts in some cases (for example a cached prompt).

    A missing or nonsensical count becomes 0 rather than failing the run: a
    wrong token total is a smaller problem than a discarded answer.
    """
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return 0
