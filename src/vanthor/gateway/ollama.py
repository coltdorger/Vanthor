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

Only the non-streaming API is used. Streaming arrives with the gateway's
streaming interface later in v0.2.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import ssl
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any, NoReturn
from urllib.parse import urlsplit

from pydantic import ValidationError

from vanthor.core.errors import (
    ConfigurationError,
    InvalidModelResponse,
    ProviderError,
    VanthorError,
)
from vanthor.core.messages import Message, Role, ToolCall, Usage
from vanthor.gateway.adapter_support import clip_detail, is_retryable_status, new_tool_call_id
from vanthor.gateway.provider import ModelRequest, ModelResponse, StopReason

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


def _reject_constant(name: str) -> NoReturn:
    # Python's json module accepts NaN and Infinity, which are not JSON and
    # which downstream schema validation and re-serialization handle badly.
    raise ValueError(f"non-standard JSON constant {name}")


def _loads(raw: bytes | str) -> Any:
    """Parse JSON strictly. Raises ``ValueError`` for anything unparsable."""
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        return json.loads(text, parse_constant=_reject_constant)
    except RecursionError as exc:  # absurdly deep nesting
        raise ValueError("JSON nesting too deep") from exc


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

    # ------------------------------------------------------------ encoding
    def _encode_request(self, request: ModelRequest) -> dict[str, Any]:
        messages: list[dict[str, Any]] = []
        if request.system:
            messages.append({"role": "system", "content": request.system})
        for message in request.messages:
            messages.extend(self._encode_message(message))
        payload: dict[str, Any] = {
            "model": request.model,
            "messages": messages,
            "stream": False,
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
                return self._read_capped(response, deadline)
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
            parsed = _loads(error.read(_MAX_ERROR_BODY_BYTES))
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
            data = _loads(raw)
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
        if wire_calls is None:
            return ()
        if not isinstance(wire_calls, list):
            raise InvalidModelResponse("ollama tool_calls was not a list")
        calls: list[ToolCall] = []
        seen: set[str] = set()
        for wire_call in wire_calls:
            function = wire_call.get("function") if isinstance(wire_call, dict) else None
            if not isinstance(function, dict):
                raise InvalidModelResponse("ollama tool call had no function object")
            name = function.get("name")
            if not isinstance(name, str) or not name:
                raise InvalidModelResponse("ollama tool call had no function name")
            call_id = wire_call.get("id")
            if (
                not isinstance(call_id, str)
                or not 0 < len(call_id) <= _MAX_ID_CHARS
                or call_id in seen
            ):
                # Most Ollama versions send no ID. One that is missing, unusable
                # or repeated within the response is replaced, never trusted.
                call_id = self._id_factory()
            seen.add(call_id)
            try:
                calls.append(
                    ToolCall(
                        id=call_id,
                        name=name,
                        arguments=_decode_arguments(function.get("arguments")),
                    )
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


def _decode_arguments(arguments: object) -> dict[str, Any]:
    """Tool arguments must end up as a JSON object, whatever the model sent."""
    if arguments is None:
        return {}  # a tool with no parameters
    if isinstance(arguments, str):
        # The native API sends an object, but some models and compatibility
        # layers send the object encoded as a string.
        try:
            arguments = _loads(arguments)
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
