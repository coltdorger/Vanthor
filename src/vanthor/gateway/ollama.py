"""Ollama adapter: local models through Ollama's ``/api/chat`` HTTP API.

This is the first real provider adapter, and it follows ADR-0011:

* It translates :mod:`vanthor.core.messages` types to Ollama's wire format
  and back. Nothing Ollama-shaped leaves this module.
* Every failure leaves as a :class:`ProviderError` (the call failed) or an
  :class:`InvalidModelResponse` (the call worked but the answer is unusable).
  Raw ``http.client``/``socket``/``json`` exceptions never escape.
* It has no dependencies beyond the standard library. The blocking HTTP call
  runs in a worker thread so the event loop, and with it the runtime's timeout
  and cancellation, keeps working while a slow local model thinks.

``complete()`` uses the non-streaming API. ``stream()`` (ADR-0013) asks for
``"stream": true`` and reads the newline-delimited JSON reply line by line.
Both paths share the request encoding, the transport error mapping and the
size and time caps.

Two rules about the worker thread, both there so that a stopped execution
stops (ADR-0013 section 9):

* It is a **daemon thread of its own**, never the event loop's default
  executor. ``asyncio.run`` waits for the default executor's threads when it
  shuts down, so a read blocked there would hold ``run_sync`` (and the CLI)
  until the socket timeout, long after ``run()`` had returned.
* The caller can **end the call from its side**. When the awaiting task is
  cancelled or a stream's consumer leaves, the socket is shut down, which
  makes the blocked read return at once. Only the worker ever reads from or
  closes the connection: the other side's single action is that shutdown.

The transport is ``http.client`` used directly. It follows no redirects and
uses no proxy, and it gives this module the socket, which is what the second
rule needs.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import json
import socket
import ssl
import sys
import threading
import time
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
from vanthor.core.messages import MAX_TOKEN_COUNT, Message, Role, ToolCall, Usage
from vanthor.gateway.adapter_support import (
    clip_detail,
    is_retryable_status,
    new_tool_call_id,
    normalize_base_url,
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
# How long connecting may take, inside the timeout above. A host that drops
# every packet never answers a connection attempt, and while ``connect()``
# blocks there is no socket yet that the caller could shut down: this is how
# long such a thread lives (issue #107, ADR-0024 decision 39).
DEFAULT_CONNECT_TIMEOUT_SECONDS = 10.0
# A chat response is a few kilobytes. The cap exists so a broken or hostile
# server cannot make the harness buffer an unbounded body.
DEFAULT_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_MAX_ERROR_BODY_BYTES = 64 * 1024
_READ_CHUNK_BYTES = 64 * 1024
_MAX_ID_CHARS = 128


class _Call:
    """One HTTP call in flight, and the only thing its caller may do to it: end it.

    The worker thread owns the connection. It registers the socket here once
    it is connected. The event-loop side calls :meth:`abort`, which shuts the
    socket down so a blocked read returns immediately instead of waiting for
    the socket timeout. ``shutdown`` (unlike ``close``) is safe to call while
    another thread is reading, and the worker still does the closing. Windows
    is the exception: there only ``close`` wakes the blocked read.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._socket: socket.socket | None = None
        self._aborted = False

    def attach(self, sock: socket.socket) -> bool:
        """Register the connected socket. False if the call was already ended."""
        with self._lock:
            if self._aborted:
                return False
            self._socket = sock
            return True

    def detach(self) -> None:
        with self._lock:
            self._socket = None

    def abort(self) -> None:
        with self._lock:
            self._aborted = True
            if self._socket is not None:
                # Already closed or never connected: there is nothing to end.
                with contextlib.suppress(OSError):
                    self._socket.shutdown(socket.SHUT_RDWR)
                if sys.platform == "win32":
                    # On Windows, shutdown() does not wake a recv() blocked in
                    # another thread; closesocket() does (it cancels pending
                    # blocking calls on the handle). socket.close() is not
                    # enough: http.client reads through makefile(), and while
                    # that file is open close() only drops a reference. So the
                    # handle itself is closed. POSIX keeps the shutdown-only
                    # path, where closing under a reader could race fd reuse.
                    #
                    # detach() first: it hands the handle over and leaves the
                    # socket object owning nothing. Closing by fileno() alone
                    # left the object believing it still owned the number, so
                    # its later close() (from the worker, or garbage
                    # collection) closed whatever socket Windows had since
                    # given that number, such as a new event loop's self-pipe.
                    with contextlib.suppress(OSError):
                        handle = self._socket.detach()
                        if handle >= 0:
                            socket.close(handle)


def _start_worker(target: Callable[[], None]) -> None:
    # A daemon thread, not the event loop's default executor: see the module
    # docstring. `target` must not raise, because nobody joins the thread.
    threading.Thread(target=target, name="vanthor-ollama-http", daemon=True).start()


async def _await_in_worker[T](work: Callable[[], T], call: _Call) -> T:
    """Run blocking ``work`` in a worker thread and wait for its result.

    If the waiting task is cancelled (the execution timed out or was
    cancelled), the call is ended from this side and the worker is left to
    finish by itself. Nothing waits for it.
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future[T] = loop.create_future()

    def settle(result: T | None, error: BaseException | None) -> None:
        if future.done():
            return  # the caller has gone
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(result)  # type: ignore[arg-type]

    def run() -> None:
        result: T | None = None
        error: BaseException | None = None
        try:
            result = work()
        except BaseException as exc:
            error = exc
        # The event loop may already be closed, in which case nobody is waiting.
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(settle, result, error)

    _start_worker(run)
    try:
        return await future
    finally:
        call.abort()


class OllamaProvider:
    """A :class:`~vanthor.gateway.provider.ModelProvider` backed by Ollama."""

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        connect_timeout_seconds: float = DEFAULT_CONNECT_TIMEOUT_SECONDS,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        id_factory: Callable[[], str] = new_tool_call_id,
    ) -> None:
        try:
            self._base_url = normalize_base_url(base_url)
        except ValueError as exc:
            raise ConfigurationError(f"invalid Ollama base URL: {exc}") from exc
        if timeout_seconds <= 0:
            raise ConfigurationError("the Ollama timeout must be greater than zero")
        if connect_timeout_seconds <= 0:
            raise ConfigurationError("the Ollama connect timeout must be greater than zero")
        if max_response_bytes <= 0:
            raise ConfigurationError("the Ollama response size cap must be greater than zero")
        parts = urlsplit(f"{self._base_url}/api/chat")
        self._host, self._port, self._path = parts.hostname or "", parts.port, parts.path
        # Only built for https. Certificates are verified against the system
        # trust store.
        self._tls = ssl.create_default_context() if parts.scheme == "https" else None
        self._timeout = float(timeout_seconds)
        # Never more than the whole call's timeout.
        self._connect_timeout = min(float(connect_timeout_seconds), self._timeout)
        self._max_response_bytes = max_response_bytes
        self._id_factory = id_factory

    @property
    def name(self) -> str:
        return "ollama"

    @property
    def base_url(self) -> str:
        return self._base_url

    async def complete(self, request: ModelRequest) -> ModelResponse:
        try:
            body = json.dumps(self._encode_request(request), allow_nan=False).encode("utf-8")
            call = _Call()
            raw = await _await_in_worker(
                lambda: self._exchange(body, self._read_capped, call), call
            )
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
            call = _Call()

            def deliver(item: bytes | VanthorError | None) -> None:
                try:
                    loop.call_soon_threadsafe(queue.put_nowait, item)
                except RuntimeError:
                    stop.set()  # the event loop is gone, so nobody is listening

            # One thread owns the HTTP response from open to close. Nothing
            # awaits it. When the consumer walks away, this side sets `stop`
            # and shuts the socket down, so the thread's current read returns
            # at once and it closes the connection.
            _start_worker(lambda: self._pump_lines(body, deliver, stop, call))
            decoder = _StreamDecoder(self._id_factory, request.model)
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
                call.abort()
            if not decoder.done:
                # The body ended without the final "done" line. That is a cut
                # connection, not a malformed answer.
                raise ProviderError(
                    "ollama closed the stream before the response was complete",
                    retryable=True,
                    unmetered=True,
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
    def _pump_lines(
        self,
        body: bytes,
        deliver: Callable[[bytes | VanthorError | None], None],
        stop: threading.Event,
        call: _Call,
    ) -> None:
        """Blocking streamed POST. Runs in a worker thread for the whole stream.

        Every line of the reply is handed to ``deliver``. A failure is handed
        over as the exception to raise, and ``None`` marks the end. Nothing is
        raised from here, because nobody awaits this thread.
        """
        try:
            self._exchange(
                body,
                lambda response, deadline: self._read_lines(response, deadline, deliver, stop),
                call,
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
                    f"ollama did not finish responding within {self._timeout:g}s",
                    retryable=True,
                    unmetered=True,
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
        self, body: bytes, consume: Callable[[http.client.HTTPResponse, float], T], call: _Call
    ) -> T:
        """POST ``body`` and let ``consume`` read the reply, mapping every
        transport failure to a :class:`ProviderError`. Blocking: runs in a
        worker thread, which owns the connection from open to close.

        ``http.client`` does exactly one thing here, a plain HTTP(S) request
        to the configured host. It has no handlers for other URL schemes,
        follows no redirects (a 3xx is an error status like any other, never
        a silent hop to another host) and reads no proxy settings, so a stray
        ``HTTP_PROXY`` variable can't reroute prompts.
        """
        deadline = time.monotonic() + self._timeout
        connection: http.client.HTTPConnection
        if self._tls is not None:
            connection = http.client.HTTPSConnection(
                self._host, self._port, timeout=self._connect_timeout, context=self._tls
            )
        else:
            connection = http.client.HTTPConnection(
                self._host, self._port, timeout=self._connect_timeout
            )
        # Until the request is on the wire a failure means no work was done.
        # After that the server may have generated (and a paid one billed)
        # an answer nobody received.
        connected = sent = False
        try:
            connection.connect()
            connected = True
            # Connecting had its own, shorter bound. From here each read has
            # the call's timeout, as before.
            connection.sock.settimeout(self._timeout)
            if not call.attach(connection.sock):
                raise ProviderError("the ollama call was abandoned before it was sent")
            connection.request(
                "POST",
                self._path,
                body=body,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "User-Agent": "vanthor",
                    "Connection": "close",
                },
            )
            sent = True
            # With "Connection: close" the response takes over the socket, so
            # it has to be closed as well as the connection.
            with connection.getresponse() as response:
                if not 200 <= response.status <= 299:
                    raise self._status_error(response.status, response)
                return consume(response, deadline)
        except VanthorError:
            raise
        except (OSError, http.client.HTTPException) as exc:
            # Timeouts, refused and reset connections are all OSError.
            raise self._transport_error(exc, connected=connected, sent=sent) from exc
        finally:
            call.detach()
            # The handle may already be closed by abort() (Windows path).
            with contextlib.suppress(OSError):
                connection.close()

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
                    f"ollama did not finish responding within {self._timeout:g}s",
                    retryable=True,
                    unmetered=True,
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
                "ollama closed the connection before the response was complete",
                retryable=True,
                unmetered=True,
            )
        return b"".join(chunks)

    def _too_large(self) -> InvalidModelResponse:
        return InvalidModelResponse(
            f"ollama response exceeded the {self._max_response_bytes}-byte limit"
        )

    def _status_error(self, status: int, response: http.client.HTTPResponse) -> ProviderError:
        detail = ""
        try:
            parsed = strict_json_loads(response.read(_MAX_ERROR_BODY_BYTES))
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

    def _transport_error(
        self, exc: Exception, *, sent: bool, connected: bool = True
    ) -> ProviderError:
        if isinstance(exc, ssl.SSLCertVerificationError):
            # A certificate problem does not fix itself between attempts.
            return ProviderError(
                f"ollama TLS certificate verification failed for {self._base_url}",
                retryable=False,
            )
        if isinstance(exc, http.client.IncompleteRead):
            # A chunked body (every streamed reply) that ended mid-way.
            return ProviderError(
                "ollama closed the connection before the response was complete",
                retryable=True,
                unmetered=True,
            )
        if isinstance(exc, TimeoutError):
            if not connected:
                return ProviderError(
                    f"cannot connect to ollama at {self._base_url}: no answer to the "
                    f"connection attempt within {self._connect_timeout:g}s. Is Ollama running?",
                    retryable=True,
                )
            return ProviderError(
                f"ollama request timed out after {self._timeout:g}s",
                retryable=True,
                unmetered=sent,
            )
        if isinstance(exc, ConnectionRefusedError):
            return ProviderError(
                f"cannot connect to ollama at {self._base_url} (connection refused). "
                "Is Ollama running?",
                retryable=True,
            )
        return ProviderError(
            f"connection to ollama at {self._base_url} failed ({type(exc).__name__})",
            retryable=True,
            unmetered=sent,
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
        try:
            return ModelResponse(
                message=Message.assistant(text=text, tool_calls=calls),
                stop_reason=stop_reason,
                usage=Usage(
                    input_tokens=_token_count(data.get("prompt_eval_count")),
                    output_tokens=_token_count(data.get("eval_count")),
                ),
                # The model that was asked for, not the "model" field of the
                # reply. The name selects the price (ADR-0012), and a server
                # must not be able to pick the price it is charged at.
                model=request.model,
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

    def __init__(self, id_factory: Callable[[], str], model: str) -> None:
        self._id_factory = id_factory
        self._model = model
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
            # The requested model, as in complete(): never the server's claim.
            yield StreamStart(model=self._model)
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
    wrong token total is a smaller problem than a discarded answer. Zero is
    also the honest value, because accounting reads it as "not reported".

    A count too large to be real is different. No number could stand in for
    it, and a server that sends one is broken or hostile, so the response is
    rejected.
    """
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        return 0
    if value > MAX_TOKEN_COUNT:
        raise InvalidModelResponse("ollama reported an impossibly large token count")
    return value
